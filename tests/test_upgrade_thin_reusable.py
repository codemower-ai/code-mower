"""Unit tests for `code-mower upgrade --to-thin-reusable` fleet migration."""
from __future__ import annotations

import base64, copy, io, json, shutil, subprocess, tempfile, unittest  # noqa: E401
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from code_mower import config, init, upgrade
from code_mower.doctor_checks.provider_review_hygiene import check_review_hygiene
from code_mower.package_rendering import _render_provider_catalog

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = ROOT / "src" / "code_mower" / "templates" / "code-mower.example.yml"
CUSTOM_CI_YML = "name: App CI\non:\n  pull_request:\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n"


def _init_repo(parent: Path, name: str, *, cfg_override: dict | None = None, profile_id: str = "recommended", extra_workflows: dict[str, str] | None = None) -> Path:
    repo = parent / name; repo.mkdir()  # noqa: E702
    if extra_workflows:
        (repo / ".github/workflows").mkdir(parents=True, exist_ok=True)
        [(repo / ".github/workflows" / n).write_text(b, encoding="utf-8") for n, b in extra_workflows.items()]
    cfg = copy.deepcopy(cfg_override) if cfg_override is not None else config.load_config(EXAMPLE_CONFIG)
    (repo / "code-mower.yml").write_text(_render_provider_catalog(cfg) if cfg_override is not None else EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
    plan = init.render_init_plan(cfg, profile_id=profile_id, config_path="code-mower.yml", repo_root=repo, source_kind="explicit_repository_config")
    with tempfile.TemporaryDirectory() as stage_raw:
        init.apply_init_plan(plan, stage := Path(stage_raw) / "out", source_root=ROOT)
        for rel in (str(e["path"]) for e in plan.data["generated_files"] if str(e["path"]) != "code-mower.yml"):
            (dst := repo / rel).parent.mkdir(parents=True, exist_ok=True); shutil.copy2(stage / rel, dst)  # noqa: E702
    return repo


def _seed_retired_tools(repo: Path) -> None:
    for rel, src_name in init.RETIRED_PRODUCT_SUPPORT_FILES:
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "src" / "code_mower" / src_name, dst)


class ThinReusableUpgradeTests(unittest.TestCase):
    @mock.patch.object(upgrade, "_verify_thin_reusable_ref", return_value=None)
    def test_zero_local_cli_cloud_repo_dry_run_apply_idempotency_and_regular_upgrade_guard(self, _mock_v: mock.MagicMock) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = config.load_config(EXAMPLE_CONFIG)
            cfg["owner_surface"]["dispatch_token_env"] = "CUSTOM_DISP_SECRET"
            for lid in ("codex", "claude_audit"): cfg["lanes"][lid]["driver"] = "hosted_bridge"  # noqa: E701
            repo = _init_repo(Path(tmp), "cloud", cfg_override=cfg, extra_workflows={"ci.yml": CUSTOM_CI_YML})
            local_seed = _init_repo(Path(tmp), "seed", extra_workflows={"ci.yml": CUSTOM_CI_YML})
            wf_dir = repo / ".github/workflows"
            [shutil.copy2(local_seed / ".github/workflows" / f, wf_dir / f) for f in ("local-audit-request.yml", "local-cli-audit.yml", "local-audit-publication.yml")]
            [(wf_dir / x).unlink(missing_ok=True) for x in ("builder-lineage-producer.yml", "code-mower-fix-round-dispatch.yml", "code-mower-gate-health.yml", "needs-owner-notify.yml", "weekly-status.yml", "claude-audit-labeler.yml", "codex-audit-labeler.yml", "codex-audit-bridge.yml", "claude-audit-bridge.yml", "audit-label-cleanup.yml", "claude-clear-stale.yml", "codex-clear-stale.yml")]
            (repo / "tools/my_app_helper.py").write_text("VALUE = 1\n", encoding="utf-8")
            before_wfs = sorted(p.name for p in wf_dir.glob("*.yml")); self.assertEqual(len(before_wfs), 6)  # noqa: E702
            with mock.patch.object(init, "_default_thin_reusable_ref", return_value="v1.12.0"), self.assertRaises(upgrade.UpgradeError): upgrade.run_upgrade(repo=repo, profile="recommended", to_thin_reusable=True, no_actionlint=True, check_bot_authors=False)  # noqa: E701
            buf = io.StringIO()
            with redirect_stdout(buf): rc = upgrade.main(["--repo", str(repo), "--profile", "recommended", "--to-thin-reusable", "--reusable-ref", "v1.14.0", "--json", "--no-actionlint"])  # noqa: E701
            dry = json.loads(buf.getvalue())
            self.assertEqual((rc, dry["mode"], dry["reusable_ref"], dry["has_local_cli_lanes"], dry["net_workflow_reduction"], dry["removed_dirs"]), (0, "dry-run", "v1.14.0", False, 3, ["tools/lane_configs"]))
            self.assertTrue(dry["files_written"] == [".github/workflows/code-mower-gate.yml", ".github/workflows/code-mower-pr-ops.yml"] and {".github/workflows/ci.yml"} <= set(dry["files_retained"]) and {"tools/audit_publication.py", "tools/audit_labeler_lib.py", "tools/lane_configs/claude.py"} <= set(dry["files_removed"]) and sorted(p.name for p in wf_dir.glob("*.yml")) == before_wfs and "net_workflow_reduction=3" in upgrade.render_upgrade_text(dry))
            thin_rep, thin_rc = upgrade.run_upgrade(repo=repo, profile="thin", to_thin_reusable=True, reusable_ref="v1.14.0", no_actionlint=True, check_bot_authors=False); self.assertEqual((thin_rc, thin_rep["profile"]), (0, "thin"))  # noqa: E702
            applied, app_rc = upgrade.run_upgrade(repo=repo, profile="recommended", to_thin_reusable=True, reusable_ref="v1.14.0", apply=True, no_actionlint=True, check_bot_authors=False)
            self.assertEqual((app_rc, applied["mode"], sorted(p.name for p in wf_dir.glob("*.yml")), sorted(p.name for p in (repo / "tools").glob("*.py")), (repo / "tools/lane_configs").exists()), (0, "apply", ["ci.yml", "code-mower-gate.yml", "code-mower-pr-ops.yml"], ["my_app_helper.py"], False))
            self.assertTrue('lane_profile: "recommended"' in (pr_ops_t := (wf_dir / "code-mower-pr-ops.yml").read_text(encoding="utf-8")) and "secrets.CUSTOM_DISP_SECRET" in pr_ops_t)
            with self.assertRaises(upgrade.UpgradeError): upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True, check_bot_authors=False)  # noqa: E701
            again, again_rc = upgrade.run_upgrade(repo=repo, profile="recommended", to_thin_reusable=True, check=True, no_actionlint=True, check_bot_authors=False); self.assertEqual((again_rc, again["reusable_ref"], again["files_written"], again["files_removed"]), (0, "v1.14.0", [], []))  # noqa: E702

    @mock.patch.object(upgrade, "_verify_thin_reusable_ref", return_value=None)
    def test_mac_studio_local_cli_repo_preserves_local_hygiene_labelers_and_doctor(self, _mock_v: mock.MagicMock) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = config.load_config(EXAMPLE_CONFIG)
            cfg["profiles"] = {k: cfg["profiles"][k] for k in ("recommended", "thin")}
            repo = _init_repo(Path(tmp), "macstudio", cfg_override=cfg, extra_workflows={"ci.yml": CUSTOM_CI_YML})
            _seed_retired_tools(repo)
            wf_dir = repo / ".github/workflows"; self.assertGreaterEqual(len(list(wf_dir.glob("*.yml"))), 14)  # noqa: E702
            report, rc = upgrade.run_upgrade(repo=repo, to_thin_reusable=True, reusable_ref="v1.14.0", apply=True, check_bot_authors=False)
            self.assertEqual((rc, report["has_local_cli_lanes"], report["net_workflow_reduction"]), (0, True, 1)); self.assertIn(report["validation"]["actionlint"], {"passed", "skipped_not_installed"})  # noqa: E702
            self.assertTrue(all((wf_dir / k).is_file() for k in ("code-mower-gate.yml", "code-mower-pr-ops.yml", "local-cli-audit.yml", "local-audit-publication.yml", "claude-audit-labeler.yml", "codex-audit-labeler.yml", "claude-clear-stale.yml", "codex-clear-stale.yml", "audit-label-cleanup.yml", "code-mower-gate-health.yml", "weekly-status.yml", "ci.yml")))
            self.assertTrue(all(not (wf_dir / g).exists() for g in ("code-mower-agent-pr-labeler.yml", "local-audit-request.yml")))
            self.assertTrue(all((repo / p).is_file() for p in ("tools/audit_publication.py", "tools/trailer_comment_labeler.py", "tools/audit_labeler_lib.py", "tools/status_report.py", "tools/run_codex_audit_pr.sh", "tools/code_mower")))
            self.assertTrue(all(not (repo / p).exists() for p in ("tools/file_locks.py", "tools/p2_cap.py", "tools/p2_graduation.py", "tools/p2_gate_bridge.py", "tools/safe_gh_comment.py")))
            self.assertEqual(check_review_hygiene("claude_audit", cfg["lanes"]["claude_audit"], repo_root=repo, profile_id="recommended", config=cfg).status, "pass")

    @mock.patch.object(upgrade, "_verify_thin_reusable_ref", return_value=None)
    def test_fail_closed_custom_wf_deps_working_dir_python_makefile_and_pin_precedence(self, _mock_v: mock.MagicMock) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            comp_ci = "name: Comp CI\non:\n  pull_request:\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: ./.github/actions/check-p2\n      - run: python3 ${{ github.workspace }}/tools/my_runner.py && gh workflow run -f \"note=a;b\" \"Code Mower Local Audit Request\"\n      - working-directory: ${{ github.workspace }}/tools\n        run: |\n          python3 ./p2_gate_bridge.py && python3 -W ignore -m p2_\\\n          cap\n"
            benign_prt = "name: Benign PRT\non:\n  pull_request_target:\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: gh workflow run other.yml -f \"note=local-cli-audit.yml\"\n"
            repo = _init_repo(Path(tmp), "guarded", extra_workflows={"ci.yml": comp_ci, "benign-prt.yml": benign_prt})
            _seed_retired_tools(repo)
            wf_dir = repo / ".github/workflows"
            (repo / ".github/actions/check-p2").mkdir(parents=True)
            (repo / ".github/actions/check-p2/action.yml").write_text("name: Check\nruns:\n  using: composite\n  steps:\n    - run: ${{ github.action_path }}/run.sh\n      shell: bash\n", encoding="utf-8")
            (repo / ".github/actions/check-p2/run.sh").write_text("#!/usr/bin/env bash\npython3 tools/p2_graduation.py\n", encoding="utf-8")
            (repo / "tools/my_runner.py").write_text("import subprocess\nsubprocess.run(['python3', 'tools/decisions.py'])\n", encoding="utf-8"); (repo / "Makefile").write_text("check:\n\tpython3 tools/safe_gh_comment.py\n", encoding="utf-8")  # noqa: E702
            (wf_dir / "code-mower-agent-pr-labeler.yml").write_text((wf_dir / "code-mower-agent-pr-labeler.yml").read_text(encoding="utf-8").replace("pull-requests: write", "pull-requests: write\n  checks: write"), encoding="utf-8")
            (repo / "tools/file_locks.py").write_text((repo / "tools/file_locks.py").read_text(encoding="utf-8") + "\n# local customization\n", encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError): upgrade.run_upgrade(repo=repo, to_thin_reusable=True, reusable_ref="v1.14.0", no_actionlint=True, check_bot_authors=False)  # noqa: E701
            report, rc = upgrade.run_upgrade(repo=repo, profile="recommended", to_thin_reusable=True, reusable_ref="v1.14.0", no_actionlint=True, check_bot_authors=False)
            self.assertTrue(rc == 0 and {".github/workflows/code-mower-agent-pr-labeler.yml", ".github/workflows/local-audit-request.yml", ".github/workflows/benign-prt.yml", "tools/file_locks.py", "tools/decisions.py", "tools/p2_cap.py", "tools/p2_graduation.py", "tools/p2_gate_bridge.py", "tools/safe_gh_comment.py"} <= set(report["files_retained"]) and any("overlap" in w and "benign-prt.yml" not in w for w in report["warnings"]))
            with self.assertRaises(upgrade.UpgradeError): upgrade.run_upgrade(repo=repo, profile="recommended", to_thin_reusable=True, reusable_ref="v1.14.0", apply=True, no_actionlint=True, check_bot_authors=False)  # noqa: E701
            cfg_na = config.load_config(EXAMPLE_CONFIG)
            for lid in ("codex", "claude_audit"): cfg_na["lanes"][lid]["driver"] = "hosted_bridge"  # noqa: E701
            cfg_na["lanes"]["advisory_local"] = {**cfg_na["lanes"]["codex"], "driver": "local_cli", "merge_authority": False, "labels": {"needs": "needs-advisory-local", "done": "advisory-local-done", "blocked": "advisory-local-blocked"}}
            cfg_na["profiles"]["recommended"]["lanes"] = [*cfg_na["profiles"]["recommended"]["lanes"], "advisory_local"]
            repo_na = _init_repo(Path(tmp), "non_auth_local", cfg_override=cfg_na, extra_workflows={"ci.yml": CUSTOM_CI_YML, "benign-prt.yml": benign_prt}); shutil.copy2(wf_dir / "local-audit-request.yml", repo_na / ".github/workflows/local-audit-request.yml")  # noqa: E702
            na_rep, na_rc = upgrade.run_upgrade(repo=repo_na, profile="recommended", to_thin_reusable=True, reusable_ref="v1.14.0", apply=True, no_actionlint=True, check_bot_authors=False)
            self.assertTrue(na_rc == 0 and (repo_na / ".github/workflows/local-audit-request.yml").is_file() and (repo_na / ".github/workflows/code-mower-pr-ops.yml").is_file() and ".github/workflows/local-audit-request.yml" in na_rep["files_retained"])
            repo2 = _init_repo(Path(tmp), "clean_sec"); pr_ops = repo2 / ".github/workflows/code-mower-pr-ops.yml"  # noqa: E702
            self.assertEqual(upgrade.run_upgrade(repo=repo2, profile="recommended", to_thin_reusable=True, reusable_ref="v1.14.0", apply=True, no_actionlint=True, check_bot_authors=False)[1], 0)
            pr_ops.write_text(pr_ops.read_text(encoding="utf-8").replace("secrets.DISPATCH_TOKEN", "secrets.CUSTOM_PAT"), encoding="utf-8")
            _, rc2 = upgrade.run_upgrade(repo=repo2, profile="recommended", to_thin_reusable=True, reusable_ref="v1.15.0", apply=True, no_actionlint=True, check_bot_authors=False)
            self.assertTrue(rc2 == 0 and "secrets.CUSTOM_PAT" in pr_ops.read_text(encoding="utf-8") and "@v1.15.0" in pr_ops.read_text(encoding="utf-8"))
            with mock.patch.object(init, "_default_thin_reusable_ref", return_value="v1.14.0"): self.assertEqual(upgrade.run_upgrade(repo=repo2, profile="recommended", to_thin_reusable=True, check=True, no_actionlint=True, check_bot_authors=False)[0]["reusable_ref"], "v1.15.0")  # noqa: E701
            pr_ops.write_text(pr_ops.read_text(encoding="utf-8").replace("name: Code Mower PR Ops", "name: Custom Ops"), encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError): upgrade.run_upgrade(repo=repo2, profile="recommended", to_thin_reusable=True, reusable_ref="v1.15.0", no_actionlint=True, check_bot_authors=False)  # noqa: E701
            repo3 = _init_repo(Path(tmp), "custom_gate")
            (g := repo3 / ".github/workflows/code-mower-gate.yml").write_text(g.read_text(encoding="utf-8") + "      - run: echo custom\n", encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError): upgrade.run_upgrade(repo=repo3, profile="recommended", to_thin_reusable=True, reusable_ref="v1.14.0", no_actionlint=True, check_bot_authors=False)  # noqa: E701

    def test_verify_upstream_reusable_ref_contract_and_flag_errors(self) -> None:
        caller = [("p.yml", "permissions: {contents: read, issues: write}\njobs:\n  pr-ops:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-pr-ops-reusable.yml@v1.14.0\n    with:\n      runtime_ref: v1.14.0\n      lane_profile: recommended\n    secrets:\n      dispatch_token: ${{ secrets.DISPATCH_TOKEN }}\n")]
        ok_b64 = base64.b64encode(b"on:\n  workflow_call:\n    inputs:\n      runtime_ref: {required: true, type: string}\n      lane_profile: {type: string}\n    secrets:\n      dispatch_token: {}\npermissions: {contents: read}\njobs:\n  pr-ops:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n").decode()
        bad_job_b64 = base64.b64encode(b"on:\n  workflow_call:\n    inputs:\n      runtime_ref: {required: true, type: string}\n      lane_profile: {type: string}\n    secrets:\n      dispatch_token: {}\njobs:\n  pr-ops:\n    runs-on: ubuntu-latest\n    steps: []\n").decode()
        bad_sec_b64 = base64.b64encode(b"on:\n  workflow_call:\n    inputs:\n      runtime_ref: {required: true, type: string}\n      lane_profile: {type: string}\n").decode()
        bad_type_b64 = base64.b64encode(b"on:\n  workflow_call:\n    inputs:\n      runtime_ref: {required: true, type: string}\n      lane_profile: {type: boolean}\n    secrets:\n      dispatch_token: {}\n").decode()
        bad_perm_b64 = base64.b64encode(b"on:\n  workflow_call:\n    inputs:\n      runtime_ref: {required: true, type: string}\n      lane_profile: {type: string}\n    secrets:\n      dispatch_token: {}\npermissions: read-all\n").decode()
        with mock.patch.object(upgrade.shutil, "which", return_value="/usr/bin/gh"):
            with mock.patch.object(upgrade.subprocess, "run", return_value=subprocess.CompletedProcess(["gh"], 0, json.dumps({"content": ok_b64}).encode(), b"")): self.assertIsNone(upgrade._verify_thin_reusable_ref("v1.14.0", caller_workflows=caller, require_verified=True))  # noqa: E701
            for proc in (subprocess.CompletedProcess(["gh"], 1, b"", b"HTTP 404: Not Found"), *(subprocess.CompletedProcess(["gh"], 0, json.dumps({"content": b}).encode(), b"") for b in (bad_job_b64, bad_sec_b64, bad_type_b64, bad_perm_b64))):
                with mock.patch.object(upgrade.subprocess, "run", return_value=proc), self.assertRaises(upgrade.UpgradeError): upgrade._verify_thin_reusable_ref("v1.14.0", caller_workflows=caller, require_verified=False)  # noqa: E701
        with mock.patch.object(upgrade.shutil, "which", return_value=None):
            self.assertIn("--apply will require verification", upgrade._verify_thin_reusable_ref("v1.14.0", caller_workflows=caller, require_verified=False) or "")
            with self.assertRaises(upgrade.UpgradeError): upgrade._verify_thin_reusable_ref("v1.14.0", caller_workflows=caller, require_verified=True)  # noqa: E701
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp), "flags")
            for kwargs in ({"reusable_ref": "v1.14.0"}, {"to_thin_reusable": True, "pin_only": True}, {"to_thin_reusable": True, "reusable_ref": "main"}, {"to_thin_reusable": True, "reusable_ref": "v1.12.0"}, {"to_thin_reusable": True, "apply": True, "dry_run": True}):
                with self.assertRaises(upgrade.UpgradeError): upgrade.run_upgrade(repo=repo, **kwargs)  # noqa: E701

    def test_issue_1305_shell_dispatch_parsing_and_input_schema_validation(self) -> None:
        # 1. Preserve dispatch targets after quoted/escaped shell operators and command substitutions.
        for cmd, expected in (
            ('gh workflow run -f ";" target1.yml', {"target1.yml"}), ("gh workflow run -f ';' --field \"&&\" --ref '|' -R owner/repo target2.yml", {"target2.yml"}),
            (r'gh workflow run -f \; -- "my;wf.yml"', {"my;wf.yml"}), ('gh workflow run -f "" target3.yml', {"target3.yml"}),
            ('gh workflow run -f ; gh workflow run target4.yml', {"target4.yml"}), ('gh workflow run -f "$(echo \';\')" target5.yml', {"target5.yml"}),
            ('GH_TOKEN=tok gh workflow run a.yml && env -u FOO BAR=1 /usr/local/bin/gh workflow run b.yml', {"a.yml", "b.yml"}),
            ('if ! gh workflow run c.yml; then out=$(gh workflow run d.yml); fi', {"c.yml", "d.yml"}),
            ('echo "$(gh workflow run e.yml)" && command -- gh workflow run f.yml', {"e.yml", "f.yml"}),
            ('timeout 30 gh workflow run g.yml; >/dev/null 2>&1 gh workflow run h.yml', {"g.yml", "h.yml"}),
            ('case "$x" in run) gh workflow run i.yml;; esac', {"i.yml"}),
            ("sudo -k gh workflow run j.yml && /usr/bin/env /usr/bin/sudo gh workflow run l.yml", {"j.yml", "l.yml"}),
            ("cat <<EOF\n$(\n  gh workflow run k.yml\n)\nEOF", {"k.yml"}), ("g\\\nh work\\\nflow >/dev/null 2>&1 run m.yml", {"m.yml"}),
            ('env -S "gh workflow" run n.yml && env "GH_TOKEN=tok" gh workflow run o.yml', {"n.yml", "o.yml"}),
            ("function run_it { gh workflow run p.yml; }; coproc bg { gh workflow run q.yml; }", {"p.yml", "q.yml"}),
            ('out=$(case "$x" in run) gh workflow run r.yml;; esac)', {"r.yml"}),
            ('out=$(echo case in); gh workflow run s.yml', {"s.yml"}),
            ('out=$(echo a\\ #b) && gh workflow run t.yml', {"t.yml"}),
            ('out=$( (case "$x" in a) gh workflow run u.yml;; esac) ) && gh workflow run v.yml', {"u.yml", "v.yml"}),
            ('out=$(echo ${a:- #b} ${c:- )} && { case "$x" in [) gh workflow run w.yml;; esac; })', {"w.yml"}),
            ('echo "${a:-\'$(gh workflow run x.yml)\'}" && out=$([[ -n "$y" && case == in ]] && gh workflow run y.yml)', {"x.yml", "y.yml"}),
            ('out=$(coproc BG case "$x" in a) gh workflow run z.yml;; esac)\nout=$(cat <<\'EOF\'\n)\nEOF\n[[ $x =~ [a)] ]] && gh workflow run z2.yml)', {"z.yml", "z2.yml"}),
            ('out=$(cat <<""\n)\n\ngh workflow run z3.yml)', {"z3.yml"}),
            ('FOO+=bar gh workflow run z4.yml && >/dev/null a["k=v"]=1 a[k=1]=2 a[0 + 1]=3 a[\'k]v\']=4 a[b[0]]+=5 a[0]\\\n=6 gh workflow run z5.yml && echo a[0 && gh workflow run z6.yml && b]=1', {"z4.yml", "z5.yml", "z6.yml"}),
            ('>&1.log gh workflow run z7.yml && bash -euo pipefail -c - "gh workflow run z8.yml" && eval "gh workflow run z9.yml" && builtin exec gh workflow run z10.yml && xargs -J {} gh workflow run z11.yml && /usr/bin/time -f "%e" flock -nE 1 --start 0 --length 16 /tmp/l gh workflow run z12.yml && taskset 0x1 sudo -nu >/dev/null root gh workflow run z13.yml && taskset -ca 0-1 env -iS >/dev/null "gh workflow" run z14.yml && flock -cn --fd >/dev/null 9 "gh workflow run z15.yml" && flock -- - -c "gh workflow run z16.yml" && flock - gh workflow run z17.yml', {"z7.yml", "z8.yml", "z9.yml", "z10.yml", "z11.yml", "z12.yml", "z13.yml", "z14.yml", "z15.yml", "z16.yml", "z17.yml"}),
            ("bash <<'EOF'\ngh workflow run z18.yml\nEOF\nbash <<<'gh workflow run z19.yml'\necho 'gh workflow run z20.yml' >& 1 |\n  env FOO=1 sh -s arg1\nprintf 'gh workflow run %s\\n' z21.yml '%s' | cat | zsh -e\nbash /dev/stdin <<<'gh workflow run z22.yml'\ncat <<'EOF' |\ngh workflow run z23.yml\nEOF\nsh /dev/fd/0\necho 'gh workflow run z24.yml' 3>&1 >/dev/null 1>&3 | bash 4<&0 </dev/null 0<&4\n(echo 'gh workflow run z25.yml') | (true; bash)\n{ echo 'gh workflow run z26.yml'; } | { set -e; cd /tmp && sh; }\n(bash) <<'EOF'\ngh workflow run z27.yml\nEOF\n{ true; sh; } <<<'gh workflow run z28.yml'\n(( x = 1 << 2 ))\nfor (( i = 0; i < (1 << 2); i++ )); do echo $(( 1 << 2 )); done\ngh workflow run z29.yml", {"z18.yml", "z19.yml", "z20.yml", "z21.yml", "%s", "z22.yml", "z23.yml", "z24.yml", "z25.yml", "z26.yml", "z27.yml", "z28.yml", "z29.yml"}),
        ):
            self.assertEqual(upgrade._extract_gh_workflow_run_targets(cmd), expected, msg=cmd)
        # 2. Require `gh` to be the command being executed (ignore args, comments, heredocs, single-quoted substs, query flags).
        for non_cmd in (
            "echo gh workflow run local-cli-audit.yml", 'printf "%s" gh workflow run local-cli-audit.yml',
            'echo foo ";" gh workflow run local-cli-audit.yml', "command -v gh workflow run local-cli-audit.yml",
            '"if" gh workflow run local-cli-audit.yml', "# gh workflow run local-cli-audit.yml",
            "cat <<'EOF'\n$(gh workflow run local-cli-audit.yml)\nEOF", "cat <<EOF\n\\$(gh workflow run local-cli-audit.yml)\nEOF",
            'echo "\ngh workflow run local-cli-audit.yml\n"', 'env -S "echo ; gh workflow run local-cli-audit.yml"',
            "args=(gh workflow run local-cli-audit.yml)", "args+=(gh workflow run local-cli-audit.yml)", "echo '$(gh workflow run local-cli-audit.yml)'", 'bash -c "echo gh workflow run local-cli-audit.yml"', 'eval "echo gh workflow run local-cli-audit.yml"', 'bash --help -c "gh workflow run local-cli-audit.yml"', "doas -C /etc/doas.conf gh workflow run local-cli-audit.yml", "builtin gh workflow run local-cli-audit.yml", "taskset -pc 0 gh workflow run local-cli-audit.yml", 'flock -c "gh workflow run local-cli-audit.yml"', 'flock -c "gh workflow run local-cli-audit.yml" /tmp/l', 'flock --fd 9 -c "gh workflow run local-cli-audit.yml" /tmp/l', 'flock -Fo /tmp/l -c "gh workflow run local-cli-audit.yml"', 'flock /tmp/l --command="gh workflow run local-cli-audit.yml"', "caffeinate -h gh workflow run local-cli-audit.yml", "bash script.sh <<<'gh workflow run local-cli-audit.yml'", "bash -n <<<'gh workflow run local-cli-audit.yml'", "bash 3<<<'gh workflow run local-cli-audit.yml'", "echo 'gh workflow run local-cli-audit.yml' >/dev/null | bash", ">/dev/null echo 'gh workflow run local-cli-audit.yml' | bash", "(echo 'gh workflow run local-cli-audit.yml') >/dev/null | bash", "(echo 'gh workflow run local-cli-audit.yml' | true) | bash", "echo 'gh workflow run local-cli-audit.yml' | (bash) </dev/null",
        ):
            self.assertEqual(upgrade._extract_gh_workflow_run_targets(non_cmd), set(), msg=non_cmd)
        # 3. Reject invalid reusable workflow input/secret declarations before pruning.
        caller = [("p.yml", "permissions: {contents: read}\njobs:\n  pr-ops:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-pr-ops-reusable.yml@v1.14.0\n    with:\n      runtime_ref: v1.14.0\n      lane_profile: ${{ needs.prep.outputs.profile }}\n    secrets:\n      dispatch_token: ${{ secrets.DISPATCH_TOKEN }}\n")]
        base_jobs = "permissions: {contents: read}\njobs:\n  pr-ops:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n"
        valid_yaml = f"on:\n  workflow_call:\n    inputs:\n      runtime_ref: {{required: true, type: string}}\n      lane_profile: {{type: string, default: recommended}}\n      yes: {{type: string, default: off}}\n      retries: {{type: number, default: '${{{{ 0x10 == 0o20 && .5 == +0.5 && 1. > -.5 }}}}'}}\n      dry: {{type: boolean, default: '${{{{ fromJSON(vars.DRY).a[*].b && startsWith(join(vars.X), ''a'') }}}}'}}\n    secrets:\n      dispatch_token:\n    outputs:\n      tag:\n        value: '${{{{ format(''{{0}}}}'', jobs.pr-ops.outputs.x) }}}}'\n{base_jobs}"
        ok_in = "    inputs:\n      runtime_ref: {required: true, type: string}\n      "
        bad_yamls = tuple(
            f"on:\n  workflow_call:\n{ok_in}{frag}\n{base_jobs}"
            for frag in (
                "lane_profile: {}\n    secrets: {dispatch_token: {}}", "lane_profile: null\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: choice}\n    secrets: {dispatch_token: {}}", "lane_profile: {type: string}\n      unused_opt: {type: bogus}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string, required: 'true'}\n    secrets: {dispatch_token: {}}", "lane_profile: {type: string, default: 42}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: 'false'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: '${{ (vars.X }}'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: '${{ vars.X && }}'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: '${{ (vars[0) ] }}'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: '${{ startsWith(!) }}'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: '${{ startsWith(vars.A &&) }}'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: '${{ startsWith(vars.A) }}'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string, extra_key: 1}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n    secrets: {dispatch_token: {default: nope}}",
                "lane_profile: {type: string}\n    unknown_wc: {}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n    secrets: {dispatch_token: {}}\n    outputs: {res: {description: ok}}",
                "lane_profile: {type: string}\n    secrets: {dispatch_token: {}}\n    outputs: {res: {value: '${{ jobs.a.outputs.x && }}'}}",
                "lane_profile: {type: string}\n    secrets: {dispatch_token: {}}\n    outputs: {res: {value: '${{ secrets.TOK }}'}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: '${{ startsWith(, vars.A) }}'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: '${{ startsWith(vars.A, , vars.B) }}'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: '${{ bogus() }}'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: '${{ -0x10 }}'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: '${{ 0X10 }}'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: '${{ secrets.TOKEN }}'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: '${{ always() }}'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: '${{ vars.A[* == 1] }}'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      lane_profile: {type: string}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: '${{ vars.a() }}'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: \"${{ 's'.x }}\"}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: '${{ * }}'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      flag: {type: boolean, default: 'prefix ${{ vars.X }}'}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n      count: {type: number, default: true}\n    secrets: {dispatch_token: {}}",
                "lane_profile: {type: string}\n    secrets:\n      dispatch_token: invalid", "lane_profile: {type: string}\n    secrets:\n      dispatch_token: {required: 'yes'}",
            )
        )
        with mock.patch.object(upgrade.shutil, "which", return_value="/usr/bin/gh"):
            ok_proc = subprocess.CompletedProcess(["gh"], 0, json.dumps({"content": base64.b64encode(valid_yaml.encode()).decode()}).encode(), b"")
            with mock.patch.object(upgrade.subprocess, "run", return_value=ok_proc):
                self.assertIsNone(upgrade._verify_thin_reusable_ref("v1.14.0", caller_workflows=caller, require_verified=True))
            for idx, bad_y in enumerate(bad_yamls):
                bad_proc = subprocess.CompletedProcess(["gh"], 0, json.dumps({"content": base64.b64encode(bad_y.encode()).decode()}).encode(), b"")
                with mock.patch.object(upgrade.subprocess, "run", return_value=bad_proc), self.assertRaises(upgrade.UpgradeError, msg=f"bad_yaml[{idx}]"):
                    upgrade._verify_thin_reusable_ref("v1.14.0", caller_workflows=caller, require_verified=False)

    @mock.patch.object(upgrade, "_verify_thin_reusable_ref", return_value=None)
    def test_issue_1305_preserve_tools_imported_by_retained_repo_code_and_echo_prt(self, _mock_v: mock.MagicMock) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = config.load_config(EXAMPLE_CONFIG)
            for lid in ("codex", "claude_audit"): cfg["lanes"][lid]["driver"] = "hosted_bridge"  # noqa: E701
            echo_prt = 'name: Echo PRT\non:\n  pull_request_target:\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo gh workflow run local-cli-audit.yml\n'
            quoted_disp = 'name: Quoted Disp\non:\n  pull_request:\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: gh workflow run -f ";" "Code Mower Local Audit Request"\n'
            repo = _init_repo(Path(tmp), "repo_imports", cfg_override=cfg, extra_workflows={"echo-prt.yml": echo_prt, "quoted-disp.yml": quoted_disp})
            _seed_retired_tools(repo)
            local_seed = _init_repo(Path(tmp), "seed_imp")
            shutil.copy2(local_seed / ".github/workflows/local-audit-request.yml", repo / ".github/workflows/local-audit-request.yml")
            for rel, body in (
                ("src/myapp/helper.py", "from tools import p2_cap\n"), ("tests/test_helper.py", "import tools.decisions\n"),
                ("src/myapp/alias_use.py", "import tools as cm_tools\nX = cm_tools.safe_gh_comment\n"), (".github/scripts/dot_use.py", 'from pathlib import Path\nP = Path("tools") / "file_locks.py"\n'),
                ("build/check.sh", "#!/usr/bin/env bash\npython3 tools/p2_graduation.py\n"), ("src/myapp/local_rel.py", "from . import p2_gate_bridge\n"),
                ("src/myapp/unrelated_bare.py", "import p2_gate_bridge\n"),
            ):
                (p := repo / rel).parent.mkdir(parents=True, exist_ok=True); p.write_text(body, encoding="utf-8")  # noqa: E702
            report, rc = upgrade.run_upgrade(repo=repo, profile="recommended", to_thin_reusable=True, reusable_ref="v1.14.0", no_actionlint=True, check_bot_authors=False)
            self.assertEqual(rc, 0)
            retained = set(report["files_retained"])
            self.assertTrue({"tools/p2_cap.py", "tools/decisions.py", "tools/safe_gh_comment.py", "tools/file_locks.py", "tools/p2_graduation.py", ".github/workflows/local-audit-request.yml"} <= retained)
            self.assertIn("tools/p2_gate_bridge.py", report["files_removed"])
            self.assertFalse(any("echo-prt.yml" in w for w in report["warnings"]))
            (repo / "scripts").mkdir(exist_ok=True); (repo / "scripts/run.py").write_text('import sys\nP = "tools"\nsys.path.insert(0, P)\n', encoding="utf-8")  # noqa: E702
            rep_pp, rc_pp = upgrade.run_upgrade(repo=repo, profile="recommended", to_thin_reusable=True, reusable_ref="v1.14.0", no_actionlint=True, check_bot_authors=False)
            self.assertEqual(rc_pp, 0); self.assertIn("tools/p2_gate_bridge.py", rep_pp["files_retained"])  # noqa: E702
            # Unreadable source directory fails closed (scan_ok=False) and prevents obsolete tool pruning.
            with mock.patch.object(upgrade.os, "walk", side_effect=lambda *a, onerror=None, **kw: (onerror(PermissionError("denied")) if onerror else None, iter(()))[1]):
                _, scan_ok = upgrade._collect_retained_tool_references(repo, {}, managed_tool_paths=set())
            self.assertFalse(scan_ok)

    @mock.patch.object(upgrade, "_verify_thin_reusable_ref", return_value=None)
    def test_thin_reusable_sync_builder_identity_reconciles_or_fails_closed(self, _mock_v: mock.MagicMock) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            legacy_cloud = config.load_config(EXAMPLE_CONFIG)
            for lid in ("codex", "claude_audit"):
                legacy_cloud["lanes"][lid]["driver"] = "hosted_bridge"
                legacy_cloud["lanes"][lid].pop("review_hygiene", None)
            for sec, k in (("labels", "builder:antigravity"), ("branch_prefixes", "antigravity/"), ("trailers", "CODE_MOWER_BUILDER:antigravity")):
                legacy_cloud["builder_identity"][sec].pop(k, None)
            cloud = _init_repo(Path(tmp), "cloud_ag", cfg_override=legacy_cloud)
            [(cloud / ".github/workflows" / x).unlink(missing_ok=True) for x in ("claude-audit-labeler.yml", "codex-audit-labeler.yml", "claude-clear-stale.yml", "codex-clear-stale.yml")]
            rep, rc = upgrade.run_upgrade(repo=cloud, profile="recommended", to_thin_reusable=True, reusable_ref="v1.14.0", apply=True, sync_builder_identity=True, no_actionlint=True, check_bot_authors=False)
            self.assertEqual(rc, 0)
            self.assertIn("code-mower.yml", rep["files_written"])
            self.assertNotIn("code-mower.yml", rep["preserved_customizations"])
            self.assertIn("builder:antigravity: antigravity", (cloud / "code-mower.yml").read_text(encoding="utf-8"))
            legacy_local = config.load_config(EXAMPLE_CONFIG)
            for sec, k in (("labels", "builder:antigravity"), ("branch_prefixes", "antigravity/"), ("trailers", "CODE_MOWER_BUILDER:antigravity")):
                legacy_local["builder_identity"][sec].pop(k, None)
            local = _init_repo(Path(tmp), "local_ag", cfg_override=legacy_local)
            with self.assertRaisesRegex(upgrade.UpgradeError, "embed builder identity"):
                upgrade.run_upgrade(repo=local, profile="recommended", to_thin_reusable=True, reusable_ref="v1.14.0", sync_builder_identity=True, no_actionlint=True, check_bot_authors=False)
