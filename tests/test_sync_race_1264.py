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
    out_dir: Path, *, excludes_author: bool = True, drop_codex_hygiene: bool = False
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
    workflow_text: str, *, branch: str, pr_labels: list[str], tmp_dir: Path, action: str = "synchronize"
) -> tuple[dict[str, str], list[str]]:
    parsed = yaml.safe_load(workflow_text)
    event_path, output_path = tmp_dir / "event.json", tmp_dir / "github_output.txt"
    output_path.write_text("", encoding="utf-8")
    event_path.write_text(
        json.dumps({
            "action": action,
            "pull_request": {
                "number": 117,
                "head": {"ref": branch, "sha": CURRENT_SHA},
                "labels": [{"name": name} for name in pr_labels],
            },
        }),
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
) -> list[list[str]]:
    apply_script = yaml.safe_load(workflow_text)["jobs"]["label"]["steps"][1]["run"]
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
        'if args[:2] == ["pr", "view"]: sys.stdout.write(Path(os.environ["FAKE_GH_LABELS"]).read_text("utf-8"))\n',
        encoding="utf-8",
    )
    gh_stub.chmod(gh_stub.stat().st_mode | stat.S_IXUSR)
    completed = subprocess.run(
        ["bash", "-c", _BASH_MAPFILE_SHIM + apply_script],
        cwd=tmp_dir,
        env={
            **os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "GH_TOKEN": "fake-human-pat", "PR_NUMBER": "117", "PR_ACTION": "synchronize",
            "GITHUB_REPOSITORY": "owner/repo", "CODE_MOWER_DISPATCH_TOKEN_ENV": "DISPATCH_TOKEN",
            "FAKE_GH_LOG": str(log_path), "FAKE_GH_LABELS": str(labels_path),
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
                ("multi_builder_excludes_both", "opened", "antigravity/handoff",
                 ["builder:codex"], "true", "antigravity", ["builder:antigravity", "needs-claude-audit"]),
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

    def test_clear_stale_handles_reopened_sha_aware_and_single_dispatch_workflow(self) -> None:
        base_pr = {
            "state": "open",
            "head": {"sha": CURRENT_SHA, "ref": "agy/unified-executive", "repo": {"full_name": "owner/repo"}},
            "base": {"ref": "main", "repo": {"default_branch": "main"}},
        }
        # Reopened triggers are configured on review-clear-stale template and live workflows.
        for rel_path in (
            "src/code_mower/templates/workflows/review-clear-stale.yml.j2",
            ".github/workflows/claude-clear-stale.yml",
            ".github/workflows/codex-clear-stale.yml",
        ):
            parsed = yaml.safe_load((ROOT / rel_path).read_text("utf-8").replace("{% raw %}", "").replace("{% endraw %}", ""))
            on_cfg = parsed.get("on") or parsed[True]
            self.assertEqual(on_cfg["pull_request_target"]["types"], ["synchronize", "reopened"], rel_path)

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
            self.assertIn("needs.prepare.outputs.requested_lane == '' || needs.prepare.outputs.requested_lane == matrix.lane.lane", raw, rel_path)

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
                    if event_type == "code-mower-local-review":
                        self.assertEqual(dispatched[0]["lane"], "claude")
                    else:
                        self.assertEqual(dispatched[0], {"pr_number": 117, "head_sha": CURRENT_SHA})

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
        self.assertIn("v1.11.0", agent_priors)
        self.assertTrue({"v1.11.0", "v1.6.2"}.issubset(req_priors))
        self.assertTrue({"v1.11.0", "v1.8.0", "v1.6.1"}.issubset(stale_priors))
        self.assertTrue({"v1.11.0", "v1.6.2"}.issubset(audit_priors))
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
            targets = (
                (".github/workflows/code-mower-agent-pr-labeler.yml", agent_priors["v1.11.0"]),
                (".github/workflows/local-audit-request.yml", req_priors["v1.11.0"]),
                (".github/workflows/codex-clear-stale.yml", stale_priors["v1.11.0"]),
                (".github/workflows/local-cli-audit.yml", audit_priors["v1.11.0"]),
            )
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
