"""Regression tests for #1264: single-owner labeler/clear-stale & builder:* matching."""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import yaml

from code_mower import audit_publication, clear_stale, config as cm_config, init as cm_init, upgrade

ROOT = Path(__file__).resolve().parents[1]
OLD_SHA = "a" * 40
CURRENT_SHA = "b" * 40
_BASH_MAPFILE_SHIM = (
    'if ! type mapfile >/dev/null 2>&1; then mapfile() { '
    '[ "${1:-}" = "-t" ] && shift; local _v="$1" _l; eval "${_v}=()"; '
    'while IFS= read -r _l || [ -n "${_l}" ]; do eval "${_v}+=(\\"\\${_l}\\")"; done; '
    '}; fi\n'
)


def _render_example_agent_labeler(
    out_dir: Path,
    *,
    excludes_author: bool = True,
    drop_codex_hygiene: bool = False,
) -> str:
    starter = ROOT / "src/code_mower/templates/code-mower.example.yml"
    cfg = cm_config.load_config(starter)
    cfg["merge_authority_excludes_author"] = excludes_author
    if drop_codex_hygiene:
        cfg["lanes"]["codex"].pop("review_hygiene", None)
    plan = cm_init.render_init_plan(
        cfg, profile_id="recommended", config_path=str(starter),
        package_command="code-mower", repo_root=ROOT,
    )
    cm_init.apply_init_plan(plan, out_dir, source_root=ROOT)
    return (out_dir / ".github/workflows/code-mower-agent-pr-labeler.yml").read_text("utf-8")


def _run_agent_plan_step(
    workflow_text: str,
    *,
    branch: str,
    pr_labels: list[str],
    tmp_dir: Path,
    action: str = "synchronize",
    pr_author: str = "",
) -> tuple[dict[str, str], list[str]]:
    parsed = yaml.safe_load(workflow_text)
    event_path, output_path = tmp_dir / "event.json", tmp_dir / "github_output.txt"
    output_path.write_text("", encoding="utf-8")
    pr_payload: dict[str, object] = {
        "number": 117,
        "head": {"ref": branch, "sha": CURRENT_SHA},
        "labels": [{"name": name} for name in pr_labels],
    }
    if pr_author:
        pr_payload["user"] = {"login": pr_author}
    event_path.write_text(
        json.dumps({"action": action, "pull_request": pr_payload}),
        encoding="utf-8",
    )
    completed = subprocess.run(
        ["bash", "-c", parsed["jobs"]["label"]["steps"][0]["run"]],
        cwd=tmp_dir,
        env={
            **os.environ,
            "PR_ACTION": action,
            "GITHUB_EVENT_PATH": str(event_path),
            "GITHUB_OUTPUT": str(output_path),
            "CODE_MOWER_AGENT_PR_RULES_JSON": parsed["env"]["CODE_MOWER_AGENT_PR_RULES_JSON"],
            "CODE_MOWER_AGENT_PR_AUTHORS_JSON": parsed["env"]["CODE_MOWER_AGENT_PR_AUTHORS_JSON"],
            "CODE_MOWER_AGENT_PR_AUDIT_LANES_JSON": parsed["env"]["CODE_MOWER_AGENT_PR_AUDIT_LANES_JSON"],
            "CODE_MOWER_AGENT_PR_CLEAR_STALE_LANES_JSON": parsed["env"]["CODE_MOWER_AGENT_PR_CLEAR_STALE_LANES_JSON"],
            "CODE_MOWER_AGENT_PR_EXCLUDE_AUTHOR": parsed["env"]["CODE_MOWER_AGENT_PR_EXCLUDE_AUTHOR"],
        },
        capture_output=True, text=True, check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(f"plan step failed ({completed.returncode}): {completed.stderr}")
    outputs = dict(line.split("=", 1) for line in output_path.read_text("utf-8").splitlines() if "=" in line)
    add_file = tmp_dir / ".code-mower-agent-add-labels.txt"
    add_labels = [x for x in add_file.read_text("utf-8").splitlines() if x] if add_file.exists() else []
    return outputs, add_labels


def _run_agent_apply_step(
    workflow_text: str,
    *,
    current_labels: list[str],
    add_labels: list[str],
    remove_labels: list[str] = (),
    lane_guards: list[tuple[str, str, str]],
    tmp_dir: Path,
    matched_builder_lane: str = "antigravity",
    matched_by_label: bool = False,
    live_head: str = CURRENT_SHA,
    comments_json: str = "[]",
    api_responses: dict[str, str] | None = None,
    extra_env: dict[str, str] | None = None,
) -> list[list[str]]:
    parsed_wf = yaml.safe_load(workflow_text)
    apply_script = parsed_wf["jobs"]["label"]["steps"][1]["run"]
    (tmp_dir / ".code-mower-agent-add-labels.txt").write_text(("\n".join(add_labels) + "\n") if add_labels else "", "utf-8")
    (tmp_dir / ".code-mower-agent-remove-labels.txt").write_text(
        ("\n".join(remove_labels) + "\n") if remove_labels else "", "utf-8"
    )
    (tmp_dir / ".code-mower-agent-lane-guards.tsv").write_text(
        "".join(f"{n}\t{d}\t{b}\n" for n, d, b in lane_guards), "utf-8"
    )
    bin_dir, log_path, labels_path = tmp_dir / "fake-bin", tmp_dir / "gh.jsonl", tmp_dir / "labels.txt"
    bin_dir.mkdir(exist_ok=True)
    labels_path.write_text(("\n".join(current_labels) + "\n") if current_labels else "", "utf-8")
    gh_stub = bin_dir / "gh"
    gh_stub.write_text(
        f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n"
        'args = sys.argv[1:]\n'
        'Path(os.environ["FAKE_GH_LOG"]).open("a", encoding="utf-8").write(json.dumps(args) + "\\n")\n'
        'routes = json.loads(os.environ.get("FAKE_API_RESPONSES", "{}"))\n'
        'lp = Path(os.environ["FAKE_GH_LABELS"])\n'
        'if args[:2] == ["pr", "view"]: sys.stdout.write(lp.read_text("utf-8"))\n'
        'elif args[:2] == ["pr", "edit"]:\n'
        '  lbls = [x for x in lp.read_text("utf-8").splitlines() if x]\n'
        '  i = 0\n'
        '  while i < len(args):\n'
        '    if args[i] == "--remove-label" and i + 1 < len(args):\n'
        '      rem = args[i + 1].lower(); lbls = [x for x in lbls if x.lower() != rem]; i += 2\n'
        '    elif args[i] == "--add-label" and i + 1 < len(args):\n'
        '      add = args[i + 1]\n'
        '      if all(x.lower() != add.lower() for x in lbls): lbls.append(add)\n'
        '      i += 2\n'
        '    else: i += 1\n'
        '  lp.write_text(("\\n".join(lbls) + "\\n") if lbls else "", encoding="utf-8")\n'
        'elif args[:1] == ["api"] and args[-1] in routes: print(routes[args[-1]])\n'
        'elif args[:1] == ["api"] and "/pulls/117" in " ".join(args) and "/reviews" not in " ".join(args): print(os.environ["FAKE_LIVE_HEAD"])\n'
        'elif args[:1] == ["api"] and "/comments" in " ".join(args): print(os.environ["FAKE_COMMENTS_JSON"])\n'
        'elif args[:1] == ["api"] and "/reviews" in " ".join(args): print("[]")\n'
        'elif args[:1] == ["api"]: print("HTTP 404 Not Found", file=sys.stderr); sys.exit(1)\n',
        encoding="utf-8",
    )
    gh_stub.chmod(gh_stub.stat().st_mode | stat.S_IXUSR)
    completed = subprocess.run(
        ["bash", "-c", _BASH_MAPFILE_SHIM + apply_script],
        cwd=tmp_dir,
        env={
            **os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "GH_TOKEN": "fake-human-pat", "PR_NUMBER": "117", "PR_HEAD_SHA": CURRENT_SHA,
            "PR_ACTION": "synchronize", "MATCHED_BUILDER_LANE": matched_builder_lane,
            "MATCHED_BY_LABEL": "true" if matched_by_label else "false",
            "CODE_MOWER_AGENT_PR_RULES_JSON": parsed_wf["env"]["CODE_MOWER_AGENT_PR_RULES_JSON"],
            "CODE_MOWER_AGENT_PR_AUDIT_LANES_JSON": parsed_wf["env"]["CODE_MOWER_AGENT_PR_AUDIT_LANES_JSON"],
            "CODE_MOWER_AGENT_PR_TRUSTED_AUTHORS_JSON": parsed_wf["env"]["CODE_MOWER_AGENT_PR_TRUSTED_AUTHORS_JSON"],
            "GITHUB_REPOSITORY": "owner/repo", "CODE_MOWER_DISPATCH_TOKEN_ENV": "DISPATCH_TOKEN",
            "FAKE_GH_LOG": str(log_path), "FAKE_GH_LABELS": str(labels_path),
            "FAKE_LIVE_HEAD": live_head, "FAKE_COMMENTS_JSON": comments_json,
            "FAKE_API_RESPONSES": json.dumps(api_responses or {}),
            **(extra_env or {}),
        },
        capture_output=True, text=True, check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(f"apply step failed ({completed.returncode}): {completed.stderr}")
    return [json.loads(line) for line in log_path.read_text("utf-8").splitlines() if line.strip()]


class SyncRace1264Tests(unittest.TestCase):
    def test_agent_pr_labeler_matches_builder_labels_honors_exclusion_and_preserves_terminal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root_tmp = Path(tmp)
            workflow_text = _render_example_agent_labeler(root_tmp / "generated")
            self.assertEqual(
                yaml.safe_load(workflow_text)["jobs"]["label"]["steps"][1]["if"],
                "steps.plan.outputs.matched == 'true' && steps.plan.outputs.has_adds == 'true'",
            )
            cases = (
                ("agy_existing_label_preserves_done", "synchronize", "agy/unified-executive",
                 ["builder:antigravity", "claude-audit-done"], "true", "antigravity", ["needs-codex-audit"]),
                ("agy_sync_preserves_all_terminal", "synchronize", "agy/unified-executive",
                 ["builder:antigravity", "claude-audit-done", "codex-audit-blocked"], "true", "antigravity", []),
                ("reopen_preserves_done_adds_missing", "reopened", "agy/unified-executive",
                 ["builder:antigravity", "claude-audit-done"], "true", "antigravity", ["needs-codex-audit"]),
                ("open_adds_all_missing_needs", "opened", "agy/unified-executive",
                 ["builder:antigravity"], "true", "antigravity", ["needs-codex-audit", "needs-claude-audit"]),
                ("case_insensitive_alias", "opened", "feat/custom",
                 ["Builder:Grok-Bot"], "true", "cursor", ["needs-codex-audit", "needs-claude-audit"]),
                ("exclude_codex_self", "opened", "feat/my-fix",
                 ["builder:codex"], "true", "codex", ["needs-claude-audit"]),
                ("exclude_claude_self", "opened", "fix/bug",
                 ["builder:claude"], "true", "claude", ["needs-codex-audit"]),
                ("same_lane_aliases_resolve_cleanly", "opened", "feat/alias",
                 ["builder:cursor", "Builder:Grok-Bot"], "true", "cursor", ["needs-codex-audit", "needs-claude-audit"]),
                ("conflicting_branch_and_builder_label_skips_edits", "opened", "antigravity/handoff",
                 ["builder:codex"], "false", None, []),
                ("conflicting_builder_labels_skips_edits", "opened", "feat/conflict",
                 ["builder:codex", "builder:claude"], "false", None, []),
                ("human_pr_unmatched", "opened", "feat/human-pr", ["tier:R"], "false", None, []),
            )
            for name, action, branch, labels, matched, lane, want_add in cases:
                with self.subTest(case=name):
                    case_dir = root_tmp / name
                    case_dir.mkdir()
                    outputs, add_labels = _run_agent_plan_step(
                        workflow_text, branch=branch, pr_labels=labels, tmp_dir=case_dir, action=action
                    )
                    self.assertEqual((outputs["matched"], outputs.get("builder_lane"), add_labels),
                                     (matched, lane, want_add))
                    if matched == "true":
                        self.assertEqual(outputs["has_adds"], "true" if want_add else "false")

            # Configured builder_identity.authors bot accounts match agent PRs even without branch
            # prefix or builder:* label; conflicting author + builder:* label fails closed (no edits).
            for name, author, labels, want_matched, want_lane, want_add in (
                ("bot_author_matches", "chatgpt-codex-connector[bot]", [], "true", "codex", ["builder:codex", "needs-claude-audit"]),
                ("conflicting_author_and_builder_label_skips_edits", "claude[bot]", ["builder:codex"], "false", None, []),
            ):
                with self.subTest(case=name):
                    case_dir = root_tmp / name
                    case_dir.mkdir()
                    outputs, add_labels = _run_agent_plan_step(
                        workflow_text, branch="feat/bot-pr", pr_labels=labels, tmp_dir=case_dir, action="opened", pr_author=author
                    )
                    self.assertEqual((outputs["matched"], outputs.get("builder_lane"), add_labels), (want_matched, want_lane, want_add))

            # A lane WITHOUT review_hygiene (no clear-stale workflow) rearms on BOTH synchronize and
            # reopened, while a lane WITH review_hygiene delegates stale terminal removal to clear-stale.
            wf_no_hyg = _render_example_agent_labeler(root_tmp / "generated-no-hyg", drop_codex_hygiene=True)
            self.assertEqual(
                json.loads(yaml.safe_load(wf_no_hyg)["env"]["CODE_MOWER_AGENT_PR_CLEAR_STALE_LANES_JSON"]),
                ["claude_audit"],
            )
            for rearm_action in ("synchronize", "reopened"):
                with self.subTest(no_hygiene_action=rearm_action):
                    no_hyg_dir = root_tmp / f"rearm_no_hygiene_{rearm_action}"
                    no_hyg_dir.mkdir()
                    outputs, add_labels = _run_agent_plan_step(
                        wf_no_hyg,
                        branch="agy/unified-executive",
                        pr_labels=["builder:antigravity", "codex-audit-done", "claude-audit-done"],
                        tmp_dir=no_hyg_dir,
                        action=rearm_action,
                    )
                    rem_file = no_hyg_dir / ".code-mower-agent-remove-labels.txt"
                    rem_labels = [x for x in rem_file.read_text("utf-8").splitlines() if x]
                    self.assertEqual(
                        (outputs["matched"], outputs["has_adds"], add_labels, rem_labels),
                        ("true", "true", ["needs-codex-audit"], ["codex-audit-done", "codex-audit-blocked"]),
                    )

            # When merge_authority_excludes_author is false, builder's own audit lane stays eligible.
            wf_no_excl = _render_example_agent_labeler(root_tmp / "generated-no-excl", excludes_author=False)
            self.assertEqual(yaml.safe_load(wf_no_excl)["env"]["CODE_MOWER_AGENT_PR_EXCLUDE_AUTHOR"], "false")
            no_excl_dir = root_tmp / "codex_no_excl"
            no_excl_dir.mkdir()
            outputs, add_labels = _run_agent_plan_step(
                wf_no_excl, branch="feat/my-fix", pr_labels=["builder:codex"], tmp_dir=no_excl_dir, action="opened"
            )
            self.assertEqual(
                (outputs["matched"], outputs.get("builder_lane"), add_labels),
                ("true", "codex", ["needs-codex-audit", "needs-claude-audit"]),
            )

    def test_agent_pr_labeler_apply_never_removes_terminal_or_overwrites_live_done(self) -> None:
        guards = [
            ("needs-codex-audit", "codex-audit-done", "codex-audit-blocked"),
            ("needs-claude-audit", "claude-audit-done", "claude-audit-blocked"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root_tmp = Path(tmp)
            workflow_text = _render_example_agent_labeler(root_tmp / "generated")
            case1, case2 = root_tmp / "apply-live-guard", root_tmp / "apply-already-needs"
            case1.mkdir()
            case2.mkdir()
            # Live label checks match case-insensitively (Claude-Audit-Done / Needs-Codex-Audit) and
            # never call --remove-label.
            calls = _run_agent_apply_step(
                workflow_text,
                current_labels=["builder:antigravity", "Claude-Audit-Done"],
                add_labels=["needs-codex-audit", "needs-claude-audit"],
                lane_guards=guards,
                tmp_dir=case1,
            )
            self.assertEqual(
                [c for c in calls if c[:2] == ["pr", "edit"]],
                [["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit"]],
            )
            calls_noop = _run_agent_apply_step(
                workflow_text,
                current_labels=["builder:antigravity", "Needs-Codex-Audit", "Needs-Claude-Audit"],
                add_labels=["needs-codex-audit", "needs-claude-audit"],
                lane_guards=guards,
                tmp_dir=case2,
            )
            self.assertEqual([c for c in calls_noop if c[:2] == ["pr", "edit"]], [])

            # For lanes without clear-stale, remove stale terminal labels BEFORE adding needs-*.
            case3 = root_tmp / "apply-remove-before-add"
            case3.mkdir()
            calls_rearm = _run_agent_apply_step(
                workflow_text,
                current_labels=["builder:antigravity", "codex-audit-done"],
                add_labels=["needs-codex-audit"],
                remove_labels=["codex-audit-done", "codex-audit-blocked"],
                lane_guards=[],
                tmp_dir=case3,
            )
            self.assertEqual(
                [c for c in calls_rearm if c[:2] == ["pr", "edit"]],
                [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit"],
                ],
            )

            # Rate-limit retry refreshes live labels, re-evaluates guards, and uses local-scoped
            # lookup counters so nested lookup retries never reset the edit retry counter.
            for retry_case, fail_all_edits, expect_rc, expect_edits in (
                ("refresh_guards_on_retry", False, 0, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit"],
                ]),
                ("bounded_edit_retries_with_nested_view_retry", True, 1, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit"],
                ]),
            ):
                with self.subTest(retry_case=retry_case):
                    rdir = root_tmp / retry_case
                    rdir.mkdir()
                    apply_script = yaml.safe_load(workflow_text)["jobs"]["label"]["steps"][1]["run"]
                    (rdir / ".code-mower-agent-add-labels.txt").write_text("needs-codex-audit\nneeds-claude-audit\n", "utf-8")
                    (rdir / ".code-mower-agent-remove-labels.txt").write_text("", "utf-8")
                    (rdir / ".code-mower-agent-lane-guards.tsv").write_text("".join(f"{n}\t{d}\t{b}\n" for n, d, b in guards), "utf-8")
                    bdir, logp, statep = rdir / "bin", rdir / "gh.jsonl", rdir / "state.json"
                    bdir.mkdir()
                    statep.write_text(json.dumps({"views": 0, "edits": 0}), "utf-8")
                    (bdir / "sleep").write_text("#!/bin/sh\nexit 0\n", "utf-8")
                    (bdir / "sleep").chmod(0o755)
                    gh_s = bdir / "gh"
                    gh_s.write_text(
                        f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n"
                        'a = sys.argv[1:]\n'
                        'Path(os.environ["L"]).open("a").write(json.dumps(a) + "\\n")\n'
                        'st = json.loads(Path(os.environ["S"]).read_text())\n'
                        'if a[:2] == ["api", "rate_limit"]: print("1"); sys.exit(0)\n'
                        'if a[:2] == ["pr", "view"]:\n'
                        '  st["views"] += 1; Path(os.environ["S"]).write_text(json.dumps(st))\n'
                        '  if st["views"] == 2: print("HTTP 429 rate limit", file=sys.stderr); sys.exit(1)\n'
                        '  print("builder:antigravity" if st["views"] == 1 else "builder:antigravity\\nclaude-audit-done"); sys.exit(0)\n'
                        'if a[:2] == ["pr", "edit"]:\n'
                        '  st["edits"] += 1; Path(os.environ["S"]).write_text(json.dumps(st))\n'
                        '  if os.environ["FAIL_ALL"] == "1" or st["edits"] == 1:\n'
                        '    print("HTTP 429 API rate limit exceeded", file=sys.stderr); sys.exit(1)\n',
                        encoding="utf-8",
                    )
                    gh_s.chmod(0o755)
                    res = subprocess.run(
                        ["bash", "-c", _BASH_MAPFILE_SHIM + apply_script],
                        cwd=rdir,
                        env={
                            **os.environ, "PATH": f"{bdir}:{os.environ.get('PATH', '')}",
                            "GH_TOKEN": "tok", "PR_NUMBER": "117", "PR_ACTION": "synchronize",
                            "GITHUB_REPOSITORY": "owner/repo", "CODE_MOWER_DISPATCH_TOKEN_ENV": "DISPATCH_TOKEN",
                            "L": str(logp), "S": str(statep), "FAIL_ALL": "1" if fail_all_edits else "0",
                        },
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(res.returncode, expect_rc, res.stderr)
                    calls_r = [json.loads(ln) for ln in logp.read_text("utf-8").splitlines() if ln.strip()]
                    self.assertEqual([c for c in calls_r if c[:2] == ["pr", "edit"]], expect_edits)

            # Conflicting live builder:* label (or vanished label-only builder signal) skips edits.
            for cname, live_lbls, matched_lane, by_label in (
                ("apply-live-conflict", ["builder:antigravity", "builder:codex"], "antigravity", False),
                ("apply-label-only-removed", ["tier:R"], "codex", True),
            ):
                with self.subTest(live_guard=cname):
                    cdir = root_tmp / cname
                    cdir.mkdir()
                    ccalls = _run_agent_apply_step(
                        workflow_text,
                        current_labels=live_lbls,
                        add_labels=["needs-codex-audit", "needs-claude-audit"],
                        remove_labels=["codex-audit-done"],
                        lane_guards=guards,
                        tmp_dir=cdir,
                        matched_builder_lane=matched_lane,
                        matched_by_label=by_label,
                    )
                    self.assertEqual([c for c in ccalls if c[:2] == ["pr", "edit"]], [])

            # Pre-first-removal freshness & author-trust guard: skips initial removal when live
            # head moved or a trusted lane verdict for CURRENT_SHA already exists, while ignoring
            # untrusted commenters and unattested github-actions[bot] comments.
            pub_run = {
                "id": 9001, "path": audit_publication.WORKFLOW, "name": audit_publication.WORKFLOW_NAME,
                "event": "repository_dispatch", "run_attempt": 1, "head_branch": "main",
                "head_sha": "c" * 40, "status": "completed", "conclusion": "success",
                "repository": {"id": 42, "full_name": "owner/repo"}, "head_repository": {"id": 42},
            }
            def _make_attested(verdict: str, cid: int) -> tuple[str, dict[str, str]]:
                val = {
                    "schema": audit_publication.SCHEMA, "repository_id": 42, "pr_number": 117,
                    "head_sha_start": CURRENT_SHA, "head_sha_end": CURRENT_SHA, "lane": "codex",
                    "verdict": verdict, "created_at": 1700000000, "source_run_id": 8001,
                    "source_run_attempt": 1, "source_job_id": 8002,
                }
                body = audit_publication.render(val, pub_run, cid)
                routes = {
                    "repos/owner/repo": json.dumps({"id": 42, "full_name": "owner/repo", "default_branch": "main"}),
                    "repos/owner/repo/actions/runs/9001": json.dumps(pub_run),
                    "repos/owner/repo/actions/runs/9001/jobs?per_page=100": json.dumps([{
                        "jobs": [{
                            "run_id": 9001, "status": "completed", "conclusion": "success",
                            "name": audit_publication.receipt_name(val, cid),
                        }],
                    }]),
                }
                return json.dumps([[{"id": cid, "user": {"login": "github-actions[bot]"}, "body": body}]]), routes

            attested_pass_json, attested_pass_routes = _make_attested("PASS", 555)
            attested_blocked_json, attested_blocked_routes = _make_attested("BLOCKED", 556)
            for pre_case, live_hd, comm_json, api_routes, env_ov, want_pre_edits in (
                ("pre_remove_skips_fresh_trusted_verdict", CURRENT_SHA, json.dumps([[
                    {"id": 101, "user": {"login": "codex-audit-bot"}, "body": f"## Codex audit\nHead SHA: {CURRENT_SHA[:8]}\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->"},
                ]]), None, None, [["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-claude-audit"]]),
                ("pre_remove_skips_trusted_env_override", CURRENT_SHA, json.dumps([[
                    {"id": 102, "user": {"login": "custom-codex-reviewer"}, "body": f"## Codex audit\nHead SHA: {CURRENT_SHA}\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->"},
                ]]), None, {"CODEX_BOT_AUTHORS": "custom-codex-reviewer"}, [["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-claude-audit"]]),
                ("pre_remove_skips_when_head_moved", OLD_SHA, "[]", None, None, [["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-claude-audit"]]),
                ("pre_remove_ignores_untrusted_commenter", CURRENT_SHA, json.dumps([[
                    {"id": 103, "user": {"login": "random-untrusted-user"}, "body": f"## Codex audit\nHead SHA: {CURRENT_SHA}\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->"},
                ]]), None, None, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit"],
                ]),
                ("pre_remove_ignores_unattested_github_actions_comment", CURRENT_SHA, json.dumps([[
                    {"id": 104, "user": {"login": "github-actions[bot]"}, "body": f"## Codex audit\nHead SHA: {CURRENT_SHA}\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->"},
                ]]), None, None, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit"],
                ]),
                ("pre_remove_preserves_attested_github_actions_publication", CURRENT_SHA, attested_pass_json, attested_pass_routes, None, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-claude-audit"],
                ]),
                ("pre_remove_ignores_mismatched_verdict_attested_publication", CURRENT_SHA, attested_blocked_json, attested_blocked_routes, None, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit"],
                ]),
                ("pre_remove_ignores_mismatched_bot_blocked_verdict", CURRENT_SHA, json.dumps([[
                    {"id": 105, "user": {"login": "codex-audit-bot"}, "body": f"## Codex audit\nHead SHA: {CURRENT_SHA}\n<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->"},
                ]]), None, None, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit"],
                ]),
                ("pre_remove_ignores_bot_progress_comment", CURRENT_SHA, json.dumps([[
                    {"id": 106, "user": {"login": "codex-audit-bot"}, "body": f"## Codex audit\nHead SHA: {CURRENT_SHA}\nReview in progress; codex-audit-done not yet issued."},
                ]]), None, None, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit"],
                ]),
                ("pre_remove_preserves_matching_verdict_line", CURRENT_SHA, json.dumps([[
                    {"id": 107, "user": {"login": "codex-audit-bot"}, "body": f"## Codex audit\nHead SHA: {CURRENT_SHA}\nVerdict: PASS"},
                ]]), None, None, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-claude-audit"],
                ]),
                ("pre_remove_ignores_old_head_sha_with_current_sha_in_prose", CURRENT_SHA, json.dumps([[
                    {"id": 108, "user": {"login": "codex-audit-bot"}, "body": f"## Codex audit\nHead SHA: {OLD_SHA}\nProse mentions {CURRENT_SHA} as follow-up.\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->"},
                ]]), None, None, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit"],
                ]),
                ("pre_remove_ignores_prose_only_sha_without_revision_header", CURRENT_SHA, json.dumps([[
                    {"id": 109, "user": {"login": "codex-audit-bot"}, "body": f"## Codex audit\nReviewed prose mentioning {CURRENT_SHA}.\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->"},
                ]]), None, None, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit"],
                ]),
                ("pre_remove_ignores_conflicting_head_sha_declarations", CURRENT_SHA, json.dumps([[
                    {"id": 110, "user": {"login": "codex-audit-bot"}, "body": f"## Codex audit\nHead SHA: {OLD_SHA}\nHead SHA: {CURRENT_SHA}\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->"},
                ]]), None, None, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit"],
                ]),
                ("pre_remove_ignores_conflicting_verdict_and_trailer", CURRENT_SHA, json.dumps([[
                    {"id": 111, "user": {"login": "codex-audit-bot"}, "body": f"## Codex audit\nHead SHA: {CURRENT_SHA}\nVerdict: BLOCKED\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->"},
                ]]), None, None, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit"],
                ]),
                ("pre_remove_preserves_done_when_prose_quotes_status_blocked", CURRENT_SHA, json.dumps([[
                    {"id": 112, "user": {"login": "codex-audit-bot"}, "body": f"## Codex Audit: PASS\nHead SHA: {CURRENT_SHA}\nSummary quotes prior finding:\nStatus: BLOCKED\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->"},
                ]]), None, None, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-claude-audit"],
                ]),
                ("pre_remove_preserves_done_when_fenced_and_quoted_blocked_metadata", CURRENT_SHA, json.dumps([[
                    {"id": 113, "user": {"login": "codex-audit-bot"}, "body": (
                        f"## Codex Audit: PASS\nHead SHA: {CURRENT_SHA}\nVerdict: PASS\n\n"
                        f"Summary:\n```text\n## Codex Audit: BLOCKED\nHead SHA: {CURRENT_SHA}\n"
                        f"Verdict: BLOCKED\n<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->\n```\n"
                        f"> Head SHA: {OLD_SHA}\n> Verdict: BLOCKED\n\n"
                        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->"
                    )},
                ]]), None, None, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-claude-audit"],
                ]),
                ("pre_remove_preserves_done_when_unclosed_fence_and_findings_counts", CURRENT_SHA, json.dumps([[
                    {"id": 114, "user": {"login": "codex-audit-bot"}, "body": (
                        f"## Codex audit\nHead SHA: {CURRENT_SHA}\nFindings: P0=0, P1=0, P2=0, P3=0\n"
                        "Codex Audit: PASS\n\n```python\n# truncated example without closing fence\n"
                        "<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->\n"
                        "[comment truncated]\n\n"
                        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->"
                    )},
                ]]), None, None, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-claude-audit"],
                ]),
                ("pre_remove_preserves_done_with_inline_summary_and_indented_example", CURRENT_SHA, json.dumps([[
                    {"id": 115, "user": {"login": "codex-audit-bot"}, "body": (
                        f"## Codex Audit: PASS\nHead SHA: {CURRENT_SHA}\n"
                        f"Summary: prior round example follows\nHead SHA: {OLD_SHA}\nVerdict: BLOCKED\n"
                        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->\n\n"
                        "    <!-- CODEX_AUDIT_STATE: codex-audit-blocked -->"
                    )},
                ]]), None, None, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-claude-audit"],
                ]),
                ("pre_remove_ignores_indented_trailing_marker_only", CURRENT_SHA, json.dumps([[
                    {"id": 116, "user": {"login": "codex-audit-bot"}, "body": (
                        f"## Codex audit\nHead SHA: {CURRENT_SHA}\n"
                        "Example trailer format:\n\n"
                        " \t<!-- CODEX_AUDIT_STATE: codex-audit-done -->"
                    )},
                ]]), None, None, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit"],
                ]),
                ("pre_remove_ignores_non_truncated_unclosed_fence_trailer", CURRENT_SHA, json.dumps([[
                    {"id": 117, "user": {"login": "codex-audit-bot"}, "body": (
                        f"## Codex audit\nHead SHA: {CURRENT_SHA}\n"
                        "```text\nExample trailer without truncation footer:\n"
                        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->"
                    )},
                ]]), None, None, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit"],
                ]),
            ):
                with self.subTest(pre_case=pre_case):
                    pdir = root_tmp / pre_case
                    pdir.mkdir()
                    pcalls = _run_agent_apply_step(
                        workflow_text,
                        current_labels=["builder:antigravity", "codex-audit-done"],
                        add_labels=["needs-codex-audit", "needs-claude-audit"],
                        remove_labels=["codex-audit-done"],
                        lane_guards=guards,
                        tmp_dir=pdir,
                        live_head=live_hd,
                        comments_json=comm_json,
                        api_responses=api_routes,
                        extra_env=env_ov,
                    )
                    self.assertEqual([c for c in pcalls if c[:2] == ["pr", "edit"]], want_pre_edits)

            # Rate-limit on terminal-label removal retries cleanly when head matches & no fresh
            # trusted same-lane verdict exists (even if another lane commented on CURRENT_SHA),
            # and skips cleanly when a fresh trusted same-lane verdict lands or head moves during backoff.
            parsed_wf = yaml.safe_load(workflow_text)
            apply_script = parsed_wf["jobs"]["label"]["steps"][1]["run"]
            for rem_case, retry_head, retry_comments_json, want_edits in (
                ("remove_retries_when_only_other_lane_commented", CURRENT_SHA, json.dumps([[
                    {"id": 201, "user": {"login": "claude-audit-bot"}, "body": f"## Claude audit\nHead SHA: {CURRENT_SHA}\n<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->"},
                    {"id": 202, "user": {"login": "codex-audit-bot"}, "body": f"## Codex audit\nHead SHA: {OLD_SHA}\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->"},
                ]]), [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit"],
                ]),
                ("remove_skips_when_fresh_same_lane_verdict_lands", CURRENT_SHA, json.dumps([[
                    {"id": 203, "user": {"login": "codex-audit-bot"}, "body": f"## Codex audit\nHead SHA: {CURRENT_SHA[:8]}\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->"},
                ]]), [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-claude-audit"],
                ]),
                ("remove_skips_when_head_moved_during_backoff", OLD_SHA, "[]", [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-claude-audit"],
                ]),
            ):
                with self.subTest(rem_case=rem_case):
                    rem_dir = root_tmp / rem_case
                    rem_dir.mkdir()
                    (rem_dir / ".code-mower-agent-add-labels.txt").write_text("needs-codex-audit\nneeds-claude-audit\n", "utf-8")
                    (rem_dir / ".code-mower-agent-remove-labels.txt").write_text("codex-audit-done\n", "utf-8")
                    (rem_dir / ".code-mower-agent-lane-guards.tsv").write_text("".join(f"{n}\t{d}\t{b}\n" for n, d, b in guards), "utf-8")
                    rbdir, rlogp, rstate = rem_dir / "bin", rem_dir / "gh.jsonl", rem_dir / "state.json"
                    rbdir.mkdir()
                    rstate.write_text(json.dumps({"rem_edits": 0, "removed": False}), "utf-8")
                    (rbdir / "sleep").write_text("#!/bin/sh\nexit 0\n", "utf-8")
                    (rbdir / "sleep").chmod(0o755)
                    rgh = rbdir / "gh"
                    rgh.write_text(
                        f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n"
                        'a = sys.argv[1:]\n'
                        'Path(os.environ["L"]).open("a").write(json.dumps(a) + "\\n")\n'
                        'st = json.loads(Path(os.environ["S"]).read_text())\n'
                        'if a[:2] == ["api", "rate_limit"]: print("1"); sys.exit(0)\n'
                        'if a[:1] == ["api"] and "/pulls/117" in " ".join(a) and "/reviews" not in " ".join(a):\n'
                        '  print(os.environ["PR_HEAD_SHA"] if st["rem_edits"] == 0 else os.environ["RETRY_HEAD"]); sys.exit(0)\n'
                        'if a[:1] == ["api"] and "/comments" in " ".join(a):\n'
                        '  print("[]" if st["rem_edits"] == 0 else os.environ["RETRY_COMMENTS_JSON"]); sys.exit(0)\n'
                        'if a[:1] == ["api"] and "/reviews" in " ".join(a): print("[]"); sys.exit(0)\n'
                        'if a[:2] == ["pr", "view"]:\n'
                        '  print("builder:antigravity" if st["removed"] else "builder:antigravity\\ncodex-audit-done"); sys.exit(0)\n'
                        'if a[:2] == ["pr", "edit"] and "--remove-label" in a:\n'
                        '  st["rem_edits"] += 1\n'
                        '  if st["rem_edits"] == 1:\n'
                        '    Path(os.environ["S"]).write_text(json.dumps(st))\n'
                        '    print("HTTP 429 API rate limit exceeded", file=sys.stderr); sys.exit(1)\n'
                        '  st["removed"] = True; Path(os.environ["S"]).write_text(json.dumps(st)); sys.exit(0)\n',
                        encoding="utf-8",
                    )
                    rgh.chmod(0o755)
                    rem_res = subprocess.run(
                        ["bash", "-c", _BASH_MAPFILE_SHIM + apply_script],
                        cwd=rem_dir,
                        env={
                            **os.environ, "PATH": f"{rbdir}:{os.environ.get('PATH', '')}",
                            "GH_TOKEN": "tok", "PR_NUMBER": "117", "PR_HEAD_SHA": CURRENT_SHA,
                            "PR_ACTION": "synchronize", "MATCHED_BUILDER_LANE": "antigravity",
                            "MATCHED_BY_LABEL": "false",
                            "CODE_MOWER_AGENT_PR_RULES_JSON": parsed_wf["env"]["CODE_MOWER_AGENT_PR_RULES_JSON"],
                            "CODE_MOWER_AGENT_PR_AUDIT_LANES_JSON": parsed_wf["env"]["CODE_MOWER_AGENT_PR_AUDIT_LANES_JSON"],
                            "CODE_MOWER_AGENT_PR_TRUSTED_AUTHORS_JSON": parsed_wf["env"]["CODE_MOWER_AGENT_PR_TRUSTED_AUTHORS_JSON"],
                            "GITHUB_REPOSITORY": "owner/repo", "CODE_MOWER_DISPATCH_TOKEN_ENV": "DISPATCH_TOKEN",
                            "L": str(rlogp), "S": str(rstate), "RETRY_HEAD": retry_head, "RETRY_COMMENTS_JSON": retry_comments_json,
                        },
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(rem_res.returncode, 0, rem_res.stderr)
                    rem_calls = [json.loads(ln) for ln in rlogp.read_text("utf-8").splitlines() if ln.strip()]
                    self.assertEqual([c for c in rem_calls if c[:2] == ["pr", "edit"]], want_edits)

            # Transient freshness-lookup failures retry with backoff; persistent failures exit non-zero
            # instead of treating removal as succeeded and suppressing needs-*.
            for lk_case, fail_err, fail_times, want_rc, want_lk_edits in (
                ("lookup_retries_rate_limit_then_succeeds", "HTTP 429 API rate limit exceeded", 1, 0, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit"],
                ]),
                ("lookup_retries_5xx_then_succeeds", "HTTP 502 Bad Gateway", 1, 0, [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-done"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit"],
                ]),
                ("lookup_persistent_error_fails_nonzero", "HTTP 502 Bad Gateway", 9, 1, []),
            ):
                with self.subTest(lookup_case=lk_case):
                    ldir = root_tmp / lk_case
                    ldir.mkdir()
                    (ldir / ".code-mower-agent-add-labels.txt").write_text("needs-codex-audit\nneeds-claude-audit\n", "utf-8")
                    (ldir / ".code-mower-agent-remove-labels.txt").write_text("codex-audit-done\n", "utf-8")
                    (ldir / ".code-mower-agent-lane-guards.tsv").write_text("".join(f"{n}\t{d}\t{b}\n" for n, d, b in guards), "utf-8")
                    lbdir, llogp, lstate = ldir / "bin", ldir / "gh.jsonl", ldir / "state.json"
                    lbdir.mkdir()
                    lstate.write_text(json.dumps({"comment_calls": 0, "removed": False}), "utf-8")
                    (lbdir / "sleep").write_text("#!/bin/sh\nexit 0\n", "utf-8")
                    (lbdir / "sleep").chmod(0o755)
                    lgh = lbdir / "gh"
                    lgh.write_text(
                        f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n"
                        'a = sys.argv[1:]\n'
                        'Path(os.environ["L"]).open("a").write(json.dumps(a) + "\\n")\n'
                        'st = json.loads(Path(os.environ["S"]).read_text())\n'
                        'if a[:2] == ["api", "rate_limit"]: print("1"); sys.exit(0)\n'
                        'if a[:1] == ["api"] and "/pulls/117" in " ".join(a) and "/reviews" not in " ".join(a): print(os.environ["PR_HEAD_SHA"]); sys.exit(0)\n'
                        'if a[:1] == ["api"] and "/comments" in " ".join(a):\n'
                        '  st["comment_calls"] += 1; Path(os.environ["S"]).write_text(json.dumps(st))\n'
                        '  if st["comment_calls"] <= int(os.environ["FAIL_TIMES"]):\n'
                        '    print(os.environ["FAIL_ERR"], file=sys.stderr); sys.exit(1)\n'
                        '  print("[]"); sys.exit(0)\n'
                        'if a[:1] == ["api"] and "/reviews" in " ".join(a): print("[]"); sys.exit(0)\n'
                        'if a[:2] == ["pr", "view"]:\n'
                        '  print("builder:antigravity" if st["removed"] else "builder:antigravity\\ncodex-audit-done"); sys.exit(0)\n'
                        'if a[:2] == ["pr", "edit"] and "--remove-label" in a:\n'
                        '  st["removed"] = True; Path(os.environ["S"]).write_text(json.dumps(st)); sys.exit(0)\n',
                        encoding="utf-8",
                    )
                    lgh.chmod(0o755)
                    lres = subprocess.run(
                        ["bash", "-c", _BASH_MAPFILE_SHIM + apply_script],
                        cwd=ldir,
                        env={
                            **os.environ, "PATH": f"{lbdir}:{os.environ.get('PATH', '')}",
                            "GH_TOKEN": "tok", "PR_NUMBER": "117", "PR_HEAD_SHA": CURRENT_SHA,
                            "PR_ACTION": "synchronize", "MATCHED_BUILDER_LANE": "antigravity",
                            "MATCHED_BY_LABEL": "false",
                            "CODE_MOWER_AGENT_PR_RULES_JSON": parsed_wf["env"]["CODE_MOWER_AGENT_PR_RULES_JSON"],
                            "CODE_MOWER_AGENT_PR_AUDIT_LANES_JSON": parsed_wf["env"]["CODE_MOWER_AGENT_PR_AUDIT_LANES_JSON"],
                            "CODE_MOWER_AGENT_PR_TRUSTED_AUTHORS_JSON": parsed_wf["env"]["CODE_MOWER_AGENT_PR_TRUSTED_AUTHORS_JSON"],
                            "GITHUB_REPOSITORY": "owner/repo", "CODE_MOWER_DISPATCH_TOKEN_ENV": "DISPATCH_TOKEN",
                            "L": str(llogp), "S": str(lstate), "FAIL_ERR": fail_err, "FAIL_TIMES": str(fail_times),
                        },
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(lres.returncode, want_rc, lres.stderr)
                    lcalls = [json.loads(ln) for ln in llogp.read_text("utf-8").splitlines() if ln.strip()]
                    self.assertEqual([c for c in lcalls if c[:2] == ["pr", "edit"]], want_lk_edits)

            # Head moving AFTER comment/review lookup (immediately before --remove-label) skips removal.
            with self.subTest(post_lookup_head_move=True):
                mdir = root_tmp / "post-lookup-head-move"
                mdir.mkdir()
                (mdir / ".code-mower-agent-add-labels.txt").write_text("needs-codex-audit\nneeds-claude-audit\n", "utf-8")
                (mdir / ".code-mower-agent-remove-labels.txt").write_text("codex-audit-done\n", "utf-8")
                (mdir / ".code-mower-agent-lane-guards.tsv").write_text("".join(f"{n}\t{d}\t{b}\n" for n, d, b in guards), "utf-8")
                mbdir, mlogp, mstate = mdir / "bin", mdir / "gh.jsonl", mdir / "state.json"
                mbdir.mkdir()
                mstate.write_text(json.dumps({"head_calls": 0}), "utf-8")
                mgh = mbdir / "gh"
                mgh.write_text(
                    f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n"
                    'a = sys.argv[1:]\n'
                    'Path(os.environ["L"]).open("a").write(json.dumps(a) + "\\n")\n'
                    'st = json.loads(Path(os.environ["S"]).read_text())\n'
                    'if a[:1] == ["api"] and "/pulls/117" in " ".join(a) and "/reviews" not in " ".join(a):\n'
                    '  st["head_calls"] += 1; Path(os.environ["S"]).write_text(json.dumps(st))\n'
                    '  print(os.environ["PR_HEAD_SHA"] if st["head_calls"] == 1 else "c" * 40); sys.exit(0)\n'
                    'if a[:1] == ["api"] and ("/comments" in " ".join(a) or "/reviews" in " ".join(a)): print("[]"); sys.exit(0)\n'
                    'if a[:2] == ["pr", "view"]: print("builder:antigravity\\ncodex-audit-done"); sys.exit(0)\n',
                    encoding="utf-8",
                )
                mgh.chmod(0o755)
                mres = subprocess.run(
                    ["bash", "-c", _BASH_MAPFILE_SHIM + apply_script],
                    cwd=mdir,
                    env={
                        **os.environ, "PATH": f"{mbdir}:{os.environ.get('PATH', '')}",
                        "GH_TOKEN": "tok", "PR_NUMBER": "117", "PR_HEAD_SHA": CURRENT_SHA,
                        "PR_ACTION": "synchronize", "MATCHED_BUILDER_LANE": "antigravity",
                        "MATCHED_BY_LABEL": "false",
                        "CODE_MOWER_AGENT_PR_RULES_JSON": parsed_wf["env"]["CODE_MOWER_AGENT_PR_RULES_JSON"],
                        "CODE_MOWER_AGENT_PR_AUDIT_LANES_JSON": parsed_wf["env"]["CODE_MOWER_AGENT_PR_AUDIT_LANES_JSON"],
                        "CODE_MOWER_AGENT_PR_TRUSTED_AUTHORS_JSON": parsed_wf["env"]["CODE_MOWER_AGENT_PR_TRUSTED_AUTHORS_JSON"],
                        "GITHUB_REPOSITORY": "owner/repo", "CODE_MOWER_DISPATCH_TOKEN_ENV": "DISPATCH_TOKEN",
                        "L": str(mlogp), "S": str(mstate),
                    },
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(mres.returncode, 0, mres.stderr)
                mcalls = [json.loads(ln) for ln in mlogp.read_text("utf-8").splitlines() if ln.strip()]
                self.assertEqual(
                    [c for c in mcalls if c[:2] == ["pr", "edit"]],
                    [["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-claude-audit"]],
                )

    def test_clear_stale_handles_reopened_sha_aware_and_single_dispatch_workflow(self) -> None:
        base_pr = {
            "state": "open",
            "head": {"sha": CURRENT_SHA, "ref": "agy/unified-executive", "repo": {"full_name": "owner/repo"}},
            "base": {"ref": "main", "repo": {"default_branch": "main"}},
        }
        # Opened, synchronize, and reopened triggers are configured on review-clear-stale workflows.
        for rel_path in (
            "src/code_mower/templates/workflows/review-clear-stale.yml.j2",
            ".github/workflows/claude-clear-stale.yml",
            ".github/workflows/codex-clear-stale.yml",
        ):
            parsed = yaml.safe_load((ROOT / rel_path).read_text("utf-8").replace("{% raw %}", "").replace("{% endraw %}", ""))
            on_cfg = parsed.get("on") or parsed[True]
            self.assertEqual(on_cfg["pull_request_target"]["types"], ["opened", "synchronize", "reopened"], rel_path)

        # On reopened: fresh same-SHA terminal label is preserved (no dispatch); stale different-SHA
        # terminal label is cleared, requeued, and dispatched once; rerun with only needs-* does NOT double-dispatch.
        fresh_comment = [{
            "id": 1, "created_at": "2026-12-06T00:00:00Z", "user": {"login": "devin-ai-integration[bot]"},
            "body": f"Head SHA: `{CURRENT_SHA}`\n<!-- DEVIN_AUDIT_STATE: devin-audit-done -->",
        }]
        stale_comment = [{
            "id": 1, "created_at": "2026-12-06T00:00:00Z", "user": {"login": "devin-ai-integration[bot]"},
            "body": f"Head SHA: `{OLD_SHA}`\n<!-- DEVIN_AUDIT_STATE: devin-audit-done -->",
        }]
        wf_argv = [
            "--lane", "devin", "--repo", "owner/repo", "--pr", "117", "--head-sha", CURRENT_SHA,
            "--dispatch-workflow", "devin-audit-bridge.yml", "--dispatch-ref", "main",
            "--dispatch-input", "pr_number={pr}", "--json",
        ]
        for case_name, labels, comments, want_apply, want_dispatch in (
            ("reopened_fresh_preserved", ["devin-audit-done"], fresh_comment, False, False),
            ("reopened_stale_requeues_once", ["devin-audit-done"], stale_comment, True, True),
            ("rerun_pending_no_double_dispatch", ["needs-devin-audit"], stale_comment, False, False),
        ):
            with self.subTest(case=case_name):
                ops: list[str] = []
                with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok"}, clear=False), \
                        mock.patch.object(clear_stale, "fetch_pull_request", return_value=base_pr), \
                        mock.patch.object(clear_stale, "fetch_issue_labels", return_value=labels), \
                        mock.patch.object(clear_stale, "fetch_issue_comments", return_value=comments), \
                        mock.patch.object(clear_stale, "fetch_pr_commit_messages", return_value=()), \
                        mock.patch.object(clear_stale, "apply_label_decision", side_effect=lambda *_a, _o=ops, **_k: _o.append("apply")), \
                        mock.patch.object(clear_stale, "dispatch_workflow", side_effect=lambda *_a, _o=ops, **_k: _o.append("dispatch")):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = clear_stale.main(wf_argv)
                self.assertEqual((rc, "apply" in ops, json.loads(out.getvalue())["dispatch_requested"]),
                                 (0, want_apply, want_dispatch))

        # local-audit-request handles [opened, reopened, synchronize, labeled] with job-level
        # (pr, head_sha) concurrency; clear-stale skips duplicate repository_dispatch on fresh
        # pull_request_target attempt 1 when needs-* was already pending, while still dispatching
        # on requeue_added=True, Actions reruns (attempt > 1), and manual workflow_dispatch.
        for rel_path in (
            "src/code_mower/templates/workflows/local-audit-request.yml.j2",
            ".github/workflows/local-audit-request.yml",
        ):
            parsed = yaml.safe_load((ROOT / rel_path).read_text("utf-8").replace("{% raw %}", "").replace("{% endraw %}", ""))
            on_cfg = parsed.get("on") or parsed[True]
            self.assertEqual(on_cfg["pull_request_target"]["types"], ["opened", "reopened", "synchronize", "labeled"], rel_path)
            self.assertNotIn("concurrency", parsed, rel_path)
            self.assertEqual(
                parsed["jobs"]["request"]["concurrency"],
                {
                    "group": "code-mower-local-audit-request-${{ github.event.pull_request.number }}-${{ github.event.pull_request.head.sha }}-${{ github.event.action == 'labeled' && github.event.label.name || 'all' }}",
                    "cancel-in-progress": True,
                },
            )
        # prepare_review accepts optional lane in ("", "claude", "codex") and rejects bogus lanes;
        # self-hosted-local-audit filters steps and isolates non-matching lane concurrency.
        class _StubIO:
            repo = "owner/repo"
            def request(self, path):
                if path == "":
                    return {"id": 1, "default_branch": "main"}
                return {
                    "number": 117,
                    "state": "open",
                    "head": {"sha": CURRENT_SHA, "repo": {"id": 1}},
                    "base": {"ref": "main", "repo": {"id": 1}},
                }
        pr_env = {
            "GITHUB_EVENT_NAME": "repository_dispatch",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_WORKFLOW_REF": f"owner/repo/{audit_publication.SOURCE_WORKFLOW}@refs/heads/main",
            "GITHUB_RUN_ATTEMPT": "1",
        }
        for valid_lane in ("codex", "claude", ""):
            res_lane = audit_publication.prepare_review(
                {"action": "code-mower-local-review", "repository": {"id": 1},
                 "client_payload": {"pr_number": 117, "head_sha": CURRENT_SHA, "lane": valid_lane}},
                pr_env, _StubIO(),
            )
            self.assertEqual(res_lane["lane"], valid_lane)
        with self.assertRaises(audit_publication.Refused):
            audit_publication.prepare_review(
                {"action": "code-mower-local-review", "repository": {"id": 1},
                 "client_payload": {"pr_number": 117, "head_sha": CURRENT_SHA, "lane": "bogus"}},
                pr_env, _StubIO(),
            )
        for rel_path in (
            "src/code_mower/templates/workflows/self-hosted-local-audit.yml.j2",
            ".github/workflows/local-cli-audit.yml",
        ):
            raw = (ROOT / rel_path).read_text("utf-8")
            self.assertIn("requested_lane:", raw, rel_path)
            self.assertIn("lanes_json:", raw, rel_path)
            self.assertIn("fromJSON(needs.prepare.outputs.lanes_json)", raw, rel_path)
            self.assertIn("needs.prepare.outputs.lanes_json != '[]'", raw, rel_path)
        live_local = yaml.safe_load((ROOT / ".github/workflows/local-cli-audit.yml").read_text("utf-8"))
        select_step = next(s for s in live_local["jobs"]["prepare"]["steps"] if s.get("id") == "select_lanes")
        with tempfile.TemporaryDirectory() as sel_tmp:
            for req_lane, want_lanes, want_ready in (("claude", ["claude"], "true"), ("", ["codex", "claude"], "true"), ("unknown", [], "false")):
                out_f = Path(sel_tmp) / f"out-{req_lane or 'all'}.txt"
                out_f.write_text("", "utf-8")
                res_s = subprocess.run(
                    ["bash", "-c", select_step["run"]],
                    env={**os.environ, "GITHUB_OUTPUT": str(out_f), "LOCAL_AUDIT_LANES_JSON": select_step["env"]["LOCAL_AUDIT_LANES_JSON"], "REQUESTED_LANE": req_lane},
                    capture_output=True, text=True, check=True,
                )
                self.assertEqual(res_s.returncode, 0)
                kv = dict(ln.split("=", 1) for ln in out_f.read_text("utf-8").splitlines() if "=" in ln)
                self.assertEqual(([x["lane"] for x in json.loads(kv["lanes_json"])], kv["ready"]), (want_lanes, want_ready))

        for dedup_case, event_type, env_extra, ev_lbls, live_lbls, want_dispatch in (
            ("fresh_pr_already_pending_deduped", "code-mower-local-review",
             {"GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_RUN_ATTEMPT": "1"},
             ["needs-claude-audit"], ["needs-claude-audit"], False),
            ("fresh_pr_custom_event_never_deduped", "custom-review-event",
             {"GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_RUN_ATTEMPT": "1"},
             ["needs-claude-audit"], ["needs-claude-audit"], True),
            ("fresh_pr_event_lacked_needs_still_dispatches", "code-mower-local-review",
             {"GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_RUN_ATTEMPT": "1"},
             ["claude-audit-done"], ["needs-claude-audit"], True),
            ("fresh_pr_requeue_added_dispatches", "code-mower-local-review",
             {"GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_RUN_ATTEMPT": "1"},
             ["claude-audit-done"], ["claude-audit-done"], True),
            ("rerun_attempt2_pending_recovers", "code-mower-local-review",
             {"GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_RUN_ATTEMPT": "2"},
             ["needs-claude-audit"], ["needs-claude-audit"], True),
            ("manual_workflow_dispatch_pending", "code-mower-local-review",
             {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ATTEMPT": "1"},
             [], ["needs-claude-audit"], True),
        ):
            with self.subTest(dedup=dedup_case), tempfile.TemporaryDirectory() as ev_tmp:
                dispatched: list[dict] = []
                ev_path = Path(ev_tmp) / "ev.json"
                ev_path.write_text(json.dumps({
                    "action": "synchronize",
                    "pull_request": {"number": 117, "head": {"sha": CURRENT_SHA}, "labels": [{"name": n} for n in ev_lbls]},
                }), encoding="utf-8")
                with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok", **env_extra}, clear=False), \
                        mock.patch.object(clear_stale, "fetch_pull_request", return_value=base_pr), \
                        mock.patch.object(clear_stale, "fetch_issue_labels", return_value=live_lbls), \
                        mock.patch.object(clear_stale, "fetch_issue_comments", return_value=[]), \
                        mock.patch.object(clear_stale, "fetch_pr_commit_messages", return_value=()), \
                        mock.patch.object(clear_stale, "apply_label_decision"), \
                        mock.patch.object(clear_stale, "dispatch_repository_event", side_effect=lambda *_a, client_payload, _d=dispatched, **_k: _d.append(client_payload)):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = clear_stale.main([
                            "--lane", "claude", "--repo", "owner/repo", "--pr", "117", "--head-sha", CURRENT_SHA,
                            "--repository-dispatch-event", event_type, "--json", "--event-path", str(ev_path),
                        ])
                self.assertEqual((rc, json.loads(out.getvalue())["dispatch_requested"], bool(dispatched)),
                                 (0, want_dispatch, want_dispatch))
                if want_dispatch:
                    self.assertEqual(dispatched[0]["lane"], "claude")

    def test_v1110_and_v1111_workflows_upgrade_cleanly(self) -> None:
        pkg_root = ROOT / "src" / "code_mower"
        wf_dir = pkg_root / "templates" / "workflows"
        baselines = upgrade._load_workflow_baselines(ROOT, pkg_root)
        agent_priors = dict(upgrade._reconstruct_prior_workflow_templates(
            "code-mower-agent-pr-labeler.yml.j2", (wf_dir / "code-mower-agent-pr-labeler.yml.j2").read_text("utf-8"), baselines
        ))
        req_priors = dict(upgrade._reconstruct_prior_workflow_templates(
            "local-audit-request.yml.j2", (wf_dir / "local-audit-request.yml.j2").read_text("utf-8"), baselines
        ))
        stale_priors = dict(upgrade._reconstruct_prior_workflow_templates(
            "review-clear-stale.yml.j2", (wf_dir / "review-clear-stale.yml.j2").read_text("utf-8"), baselines
        ))
        audit_priors = dict(upgrade._reconstruct_prior_workflow_templates(
            "self-hosted-local-audit.yml.j2", (wf_dir / "self-hosted-local-audit.yml.j2").read_text("utf-8"), baselines
        ))
        self.assertTrue({"v1.11.2", "v1.11.0"}.issubset(agent_priors))
        self.assertTrue({"v1.11.0", "v1.6.2"}.issubset(req_priors))
        self.assertTrue({"v1.11.2", "v1.11.0", "v1.8.0", "v1.6.1"}.issubset(stale_priors))
        self.assertTrue({"v1.11.2", "v1.11.0", "v1.6.2"}.issubset(audit_priors))
        with tempfile.TemporaryDirectory() as tmp:
            repo, stage = Path(tmp) / "repo", Path(tmp) / "stage"
            repo.mkdir()
            starter = ROOT / "src/code_mower/templates/code-mower.example.yml"
            cfg_path = repo / "code-mower.yml"
            cfg_path.write_text(starter.read_text("utf-8"), encoding="utf-8")
            plan = cm_init.render_init_plan(
                cm_config.load_config(cfg_path), profile_id="recommended", config_path=str(cfg_path),
                package_command="code-mower", repo_root=repo, source_kind="explicit_repository_config",
            )
            cm_init.apply_init_plan(plan, stage, source_root=ROOT)
            for entry in plan.data["generated_files"]:
                rel = str(entry["path"])
                if rel != "code-mower.yml":
                    dst = repo / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(stage / rel, dst)
            entries = {str(e["path"]): e for e in plan.data["generated_files"]}
            for ver, targets in (
                ("v1.11.0", (
                    (".github/workflows/code-mower-agent-pr-labeler.yml", agent_priors["v1.11.0"]),
                    (".github/workflows/local-audit-request.yml", req_priors["v1.11.0"]),
                    (".github/workflows/codex-clear-stale.yml", stale_priors["v1.11.0"]),
                    (".github/workflows/local-cli-audit.yml", audit_priors["v1.11.0"]),
                )),
                ("v1.11.2", (
                    (".github/workflows/code-mower-agent-pr-labeler.yml", agent_priors["v1.11.2"]),
                    (".github/workflows/codex-clear-stale.yml", stale_priors["v1.11.2"]),
                    (".github/workflows/local-cli-audit.yml", audit_priors["v1.11.2"]),
                )),
            ):
                with self.subTest(prior_version=ver):
                    heads = {rel: (repo / rel).read_text("utf-8") for rel, _ in targets}
                    for rel, prior_raw in targets:
                        (repo / rel).write_text(
                            upgrade._render_workflow_template_text(cm_init, prior_raw, entries[rel]), encoding="utf-8"
                        )
                    res, code = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                    self.assertEqual((code, res.get("preserved_overrides")), (0, []))
                    for rel, head_text in heads.items():
                        self.assertEqual((repo / rel).read_text("utf-8"), head_text, rel)


if __name__ == "__main__":
    unittest.main()
