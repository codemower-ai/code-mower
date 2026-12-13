"""Regression tests for #1264: synchronize race and builder:* label matching."""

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

from code_mower import clear_stale, config as cm_config, init as cm_init, upgrade

ROOT = Path(__file__).resolve().parents[1]
CURRENT_SHA = "b" * 40
_BASH_MAPFILE_SHIM = (
    'if ! type mapfile >/dev/null 2>&1; then mapfile() { '
    '[ "${1:-}" = "-t" ] && shift; local _v="$1" _l; eval "${_v}=()"; '
    'while IFS= read -r _l || [ -n "${_l}" ]; do eval "${_v}+=(\\"\\${_l}\\")"; done; '
    '}; fi\n'
)


def _render_example_agent_labeler(out_dir: Path, *, excludes_author: bool = True) -> str:
    starter = ROOT / "src/code_mower/templates/code-mower.example.yml"
    cfg = cm_config.load_config(starter)
    cfg["merge_authority_excludes_author"] = excludes_author
    plan = cm_init.render_init_plan(
        cfg, profile_id="recommended", config_path=str(starter),
        package_command="code-mower", repo_root=ROOT,
    )
    cm_init.apply_init_plan(plan, out_dir, source_root=ROOT)
    return (out_dir / ".github/workflows/code-mower-agent-pr-labeler.yml").read_text("utf-8")


def _run_agent_plan_step(
    workflow_text: str, *, branch: str, pr_labels: list[str], tmp_dir: Path, action: str = "synchronize"
) -> tuple[dict[str, str], list[str], list[str]]:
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
            "CODE_MOWER_AGENT_PR_EXCLUDE_AUTHOR": parsed["env"]["CODE_MOWER_AGENT_PR_EXCLUDE_AUTHOR"],
        },
        capture_output=True, text=True, check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(f"plan step failed ({completed.returncode}): {completed.stderr}")
    outputs = dict(line.split("=", 1) for line in output_path.read_text("utf-8").splitlines() if "=" in line)
    add_file, rem_file = tmp_dir / ".code-mower-agent-add-labels.txt", tmp_dir / ".code-mower-agent-remove-labels.txt"
    add_labels = [x for x in add_file.read_text("utf-8").splitlines() if x] if add_file.exists() else []
    rem_labels = [x for x in rem_file.read_text("utf-8").splitlines() if x] if rem_file.exists() else []
    return outputs, add_labels, rem_labels


def _run_agent_apply_step(
    workflow_text: str, *, current_labels: list[str], add_labels: list[str], remove_labels: list[str], tmp_dir: Path
) -> list[list[str]]:
    apply_script = yaml.safe_load(workflow_text)["jobs"]["label"]["steps"][1]["run"]
    (tmp_dir / ".code-mower-agent-add-labels.txt").write_text(("\n".join(add_labels) + "\n") if add_labels else "", "utf-8")
    (tmp_dir / ".code-mower-agent-remove-labels.txt").write_text(("\n".join(remove_labels) + "\n") if remove_labels else "", "utf-8")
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
    def test_agent_pr_labeler_matches_existing_builder_labels_with_author_exclusion(self) -> None:
        all_rem = ["codex-audit-done", "codex-audit-blocked", "claude-audit-done", "claude-audit-blocked"]
        with tempfile.TemporaryDirectory() as tmp:
            root_tmp = Path(tmp)
            workflow_text = _render_example_agent_labeler(root_tmp / "generated")
            cases = (
                ("agy_existing_label", "agy/unified-executive", ["builder:antigravity", "claude-audit-done"],
                 "true", "antigravity", ["needs-codex-audit", "needs-claude-audit"], all_rem),
                ("case_insensitive_alias", "feat/custom", ["Builder:Grok-Bot"],
                 "true", "cursor", ["needs-codex-audit", "needs-claude-audit"], all_rem),
                ("exclude_codex_self", "feat/my-fix", ["builder:codex", "claude-audit-done"],
                 "true", "codex", ["needs-claude-audit"], ["claude-audit-done", "claude-audit-blocked"]),
                ("exclude_claude_self", "fix/bug", ["builder:claude"],
                 "true", "claude", ["needs-codex-audit"], ["codex-audit-done", "codex-audit-blocked"]),
                ("multi_builder_excludes_both", "antigravity/handoff", ["builder:codex"],
                 "true", "antigravity", ["builder:antigravity", "needs-claude-audit"], ["claude-audit-done", "claude-audit-blocked"]),
                ("human_pr_unmatched", "feat/human-pr", ["tier:R"], "false", None, [], []),
            )
            for name, branch, labels, matched, lane, want_add, want_rem in cases:
                with self.subTest(case=name):
                    case_dir = root_tmp / name
                    case_dir.mkdir()
                    outputs, add_labels, rem_labels = _run_agent_plan_step(
                        workflow_text, branch=branch, pr_labels=labels, tmp_dir=case_dir
                    )
                    self.assertEqual((outputs["matched"], outputs.get("builder_lane"), add_labels, rem_labels),
                                     (matched, lane, want_add, want_rem))

            # When merge_authority_excludes_author is false, builder's own audit lane stays eligible.
            wf_no_excl = _render_example_agent_labeler(root_tmp / "generated-no-excl", excludes_author=False)
            self.assertEqual(yaml.safe_load(wf_no_excl)["env"]["CODE_MOWER_AGENT_PR_EXCLUDE_AUTHOR"], "false")
            no_excl_dir = root_tmp / "codex_no_excl"
            no_excl_dir.mkdir()
            outputs, add_labels, rem_labels = _run_agent_plan_step(
                wf_no_excl, branch="feat/my-fix", pr_labels=["builder:codex", "claude-audit-done"], tmp_dir=no_excl_dir
            )
            self.assertEqual(
                (outputs["matched"], outputs.get("builder_lane"), add_labels, rem_labels),
                ("true", "codex", ["needs-codex-audit", "needs-claude-audit"], all_rem),
            )

            # On reopened/opened (head unchanged), preserve existing terminal done/blocked labels and
            # only add needs-* for lanes lacking done, blocked, and needs-*.
            reopen_cases = (
                ("reopen_preserves_done_adds_missing", "reopened", "agy/unified-executive",
                 ["builder:antigravity", "claude-audit-done"], ["needs-codex-audit"], []),
                ("reopen_preserves_all_terminal", "reopened", "agy/unified-executive",
                 ["builder:antigravity", "claude-audit-done", "codex-audit-blocked"], [], []),
                ("reopen_prefix_preserves_done", "reopened", "antigravity/feat",
                 ["builder:antigravity", "claude-audit-done"], ["builder:antigravity", "needs-codex-audit"], []),
                ("open_adds_all_missing_needs", "opened", "agy/unified-executive",
                 ["builder:antigravity"], ["needs-codex-audit", "needs-claude-audit"], []),
            )
            for name, action, branch, labels, want_add, want_rem in reopen_cases:
                with self.subTest(case=name):
                    case_dir = root_tmp / name
                    case_dir.mkdir()
                    outputs, add_labels, rem_labels = _run_agent_plan_step(
                        workflow_text, branch=branch, pr_labels=labels, tmp_dir=case_dir, action=action
                    )
                    self.assertEqual((outputs["matched"], add_labels, rem_labels), ("true", want_add, want_rem))

    def test_agent_pr_labeler_adds_needs_before_removing_terminal_and_preserves_existing_needs(self) -> None:
        rem = ["codex-audit-done", "codex-audit-blocked", "claude-audit-done", "claude-audit-blocked"]
        with tempfile.TemporaryDirectory() as tmp:
            root_tmp = Path(tmp)
            workflow_text = _render_example_agent_labeler(root_tmp / "generated")
            case1, case2 = root_tmp / "apply-rearm", root_tmp / "apply-already-needs"
            case1.mkdir()
            case2.mkdir()
            calls = _run_agent_apply_step(
                workflow_text,
                current_labels=["builder:antigravity", "claude-audit-done", "codex-audit-blocked"],
                add_labels=["needs-codex-audit", "needs-claude-audit"], remove_labels=rem, tmp_dir=case1,
            )
            self.assertEqual(
                [c for c in calls if c[:2] == ["pr", "edit"]],
                [
                    ["pr", "edit", "117", "--repo", "owner/repo", "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "codex-audit-blocked"],
                    ["pr", "edit", "117", "--repo", "owner/repo", "--remove-label", "claude-audit-done"],
                ],
            )
            calls_noop = _run_agent_apply_step(
                workflow_text,
                current_labels=["builder:antigravity", "needs-codex-audit", "needs-claude-audit"],
                add_labels=["needs-codex-audit", "needs-claude-audit"], remove_labels=rem, tmp_dir=case2,
            )
            self.assertEqual([c for c in calls_noop if c[:2] == ["pr", "edit"]], [])

    def test_synchronize_interleavings_never_drop_needs_or_miss_dispatch(self) -> None:
        base_pr = {
            "state": "open",
            "head": {"sha": CURRENT_SHA, "ref": "agy/unified-executive", "repo": {"full_name": "owner/repo"}},
            "base": {"ref": "main", "repo": {"default_branch": "main"}},
        }
        snapshots = (
            ("pre_agent_add", ["builder:antigravity", "claude-audit-done"], ["apply", "dispatch"]),
            ("mid_agent_transition", ["builder:antigravity", "needs-claude-audit", "claude-audit-done"], ["apply", "dispatch"]),
            ("post_agent_remove", ["builder:antigravity", "needs-claude-audit"], ["dispatch"]),
        )
        for name, observed_labels, expected_calls in snapshots:
            with self.subTest(interleaving=name):
                calls: list[tuple[str, object]] = []

                def fake_apply(_repo, decision, tokens, _calls=calls):
                    _calls.append(("apply", (decision.add_label, decision.remove_labels)))

                def fake_dispatch(repo, event_type, *, client_payload, tokens, _calls=calls):
                    _calls.append(("dispatch", (repo, event_type, client_payload)))

                with mock.patch.dict(
                    os.environ, {"GITHUB_TOKEN": "tok", "GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_RUN_ATTEMPT": "1"}, clear=False
                ), mock.patch.object(clear_stale, "fetch_pull_request", return_value=base_pr), mock.patch.object(
                    clear_stale, "fetch_issue_labels", return_value=observed_labels
                ), mock.patch.object(clear_stale, "fetch_issue_comments", return_value=[]), mock.patch.object(
                    clear_stale, "fetch_pr_commit_messages", return_value=()
                ), mock.patch.object(clear_stale, "apply_label_decision", side_effect=fake_apply), mock.patch.object(
                    clear_stale, "dispatch_repository_event", side_effect=fake_dispatch
                ):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = clear_stale.main([
                            "--lane", "claude", "--repo", "owner/repo", "--pr", "117",
                            "--head-sha", CURRENT_SHA, "--repository-dispatch-event", "code-mower-local-review", "--json",
                        ])
                self.assertEqual(rc, 0)
                self.assertTrue(json.loads(out.getvalue())["dispatch_requested"])
                self.assertEqual([kind for kind, _ in calls], expected_calls)
                for kind, data in calls:
                    if kind == "apply":
                        add_lbl, rm_lbls = data
                        self.assertEqual(add_lbl, "needs-claude-audit")
                        self.assertNotIn("needs-claude-audit", rm_lbls)

        for rel_path in (
            "src/code_mower/templates/workflows/local-audit-request.yml.j2",
            ".github/workflows/local-audit-request.yml",
        ):
            parsed = yaml.safe_load((ROOT / rel_path).read_text("utf-8").replace("{% raw %}", "").replace("{% endraw %}", ""))
            self.assertNotIn("concurrency", parsed, rel_path)
            self.assertEqual(
                parsed["jobs"]["request"]["concurrency"],
                {
                    "group": "code-mower-local-audit-request-${{ github.event.pull_request.number }}-${{ github.event.pull_request.head.sha }}",
                    "cancel-in-progress": True,
                },
            )
        live_rules = json.loads(
            yaml.safe_load((ROOT / ".github/workflows/code-mower-agent-pr-labeler.yml").read_text("utf-8"))["env"][
                "CODE_MOWER_AGENT_PR_RULES_JSON"
            ]
        )
        self.assertTrue({"antigravity", "codex", "claude"}.issubset({r["builder_lane"] for r in live_rules}))

        # Direct --dispatch-workflow dispatches whenever needs-* is active on synchronize (even if
        # agent-pr-labeler already added needs-* and removed stale done/blocked before clear-stale ran),
        # while still respecting missing needs-*, author-exclusion, and dispatch_blocked errors.
        wf_argv = [
            "--lane", "devin", "--repo", "owner/repo", "--pr", "117", "--head-sha", CURRENT_SHA,
            "--dispatch-workflow", "devin-audit-bridge.yml", "--dispatch-ref", "main",
            "--dispatch-input", "pr_number={pr}", "--json",
        ]
        excl_env = {
            "GITHUB_TOKEN": "tok",
            "CODE_MOWER_AUTHOR_EXCLUSION_JSON": json.dumps({"enabled": True, "labels": {"builder:devin": "devin"}}),
        }
        for wf_case, wf_labels, commit_side_effect, want_rc, want_dispatch in (
            ("pre_added_needs_with_stale_done", ["builder:antigravity", "needs-devin-audit", "devin-audit-done"], None, 0, True),
            ("labeler_finished_first_needs_only", ["builder:antigravity", "needs-devin-audit"], None, 0, True),
            ("unlabeled_no_dispatch", ["builder:antigravity"], None, 0, False),
            ("author_excluded_no_dispatch", ["builder:devin", "needs-devin-audit"], None, 0, False),
            ("dispatch_blocked_error_no_dispatch", ["builder:antigravity", "needs-devin-audit"], OSError("boom"), 1, False),
        ):
            with self.subTest(direct_dispatch=wf_case):
                wf_calls: list[str] = []
                commit_mock = (
                    mock.patch.object(clear_stale, "fetch_pr_commit_messages", side_effect=commit_side_effect)
                    if commit_side_effect is not None
                    else mock.patch.object(clear_stale, "fetch_pr_commit_messages", return_value=())
                )
                with mock.patch.dict(os.environ, excl_env, clear=False), \
                        mock.patch.object(clear_stale, "fetch_pull_request", return_value=base_pr), \
                        mock.patch.object(clear_stale, "fetch_issue_labels", return_value=wf_labels), \
                        mock.patch.object(clear_stale, "fetch_issue_comments", return_value=[]), \
                        commit_mock, \
                        mock.patch.object(clear_stale, "apply_label_decision"), \
                        mock.patch.object(clear_stale, "github_request_with_fallback"), \
                        mock.patch.object(clear_stale, "dispatch_workflow", side_effect=lambda _r, w, _c=wf_calls, **_: _c.append(w)):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = clear_stale.main(wf_argv)
                self.assertEqual((rc, json.loads(out.getvalue())["dispatch_requested"], bool(wf_calls)),
                                 (want_rc, want_dispatch, want_dispatch))

    def test_v1110_agent_labeler_and_local_audit_request_upgrade_cleanly(self) -> None:
        pkg_root = ROOT / "src" / "code_mower"
        wf_dir = pkg_root / "templates" / "workflows"
        baselines = upgrade._load_workflow_baselines(ROOT, pkg_root)
        agent_priors = dict(
            upgrade._reconstruct_prior_workflow_templates(
                "code-mower-agent-pr-labeler.yml.j2", (wf_dir / "code-mower-agent-pr-labeler.yml.j2").read_text("utf-8"), baselines
            )
        )
        req_priors = dict(
            upgrade._reconstruct_prior_workflow_templates(
                "local-audit-request.yml.j2", (wf_dir / "local-audit-request.yml.j2").read_text("utf-8"), baselines
            )
        )
        self.assertIn("v1.11.0", agent_priors)
        self.assertTrue({"v1.11.0", "v1.6.2"}.issubset(req_priors))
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
            agent_path, req_path = repo / ".github/workflows/code-mower-agent-pr-labeler.yml", repo / ".github/workflows/local-audit-request.yml"
            head_agent, head_req = agent_path.read_text("utf-8"), req_path.read_text("utf-8")
            v1110_agent = upgrade._render_workflow_template_text(
                cm_init, agent_priors["v1.11.0"], entries[".github/workflows/code-mower-agent-pr-labeler.yml"]
            )
            v1110_req = upgrade._render_workflow_template_text(
                cm_init, req_priors["v1.11.0"], entries[".github/workflows/local-audit-request.yml"]
            )
            self.assertNotIn("rule_builder_labels", v1110_agent)
            self.assertNotIn("builder:codex", v1110_agent)
            self.assertNotIn("concurrency:", v1110_req)
            agent_path.write_text(v1110_agent, encoding="utf-8")
            req_path.write_text(v1110_req, encoding="utf-8")
            res, code = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual((code, res.get("preserved_overrides")), (0, []))
            self.assertEqual((agent_path.read_text("utf-8"), req_path.read_text("utf-8")), (head_agent, head_req))


if __name__ == "__main__":
    unittest.main()
