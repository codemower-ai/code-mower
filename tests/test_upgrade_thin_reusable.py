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
