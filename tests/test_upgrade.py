"""Unit and integration tests for single-command `code-mower upgrade`."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import yaml

from code_mower import cli, config, init, upgrade, workflow_actionlint
from code_mower.package_rendering import _render_provider_catalog

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = ROOT / "src" / "code_mower" / "templates" / "code-mower.example.yml"


def _make_repo(
    parent: Path, name: str = "repo", *, builders: tuple[str, ...] = (),
    profile_id: str = "recommended", cfg_override: dict | None = None,
) -> Path:
    repo = parent / name
    repo.mkdir()
    cfg = copy.deepcopy(cfg_override) if cfg_override is not None else config.load_config(EXAMPLE_CONFIG)
    cfg_path = repo / "code-mower.yml"
    cfg_path.write_text(
        _render_provider_catalog(cfg) if cfg_override is not None else EXAMPLE_CONFIG.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    plan = init.render_init_plan(
        cfg, profile_id=profile_id, config_path=str(cfg_path),
        builders=builders, repo_root=repo, source_kind="explicit_repository_config",
    )
    with tempfile.TemporaryDirectory() as stage_raw:
        stage = Path(stage_raw) / "out"
        init.apply_init_plan(plan, stage, source_root=ROOT)
        for entry in plan.data["generated_files"]:
            rel = str(entry["path"])
            if rel == "code-mower.yml":
                continue
            dst = repo / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(stage / rel, dst)
    return repo


class UpgradeTests(unittest.TestCase):
    def test_fresh_init_repo_check_is_clean_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            report, code = upgrade.run_upgrade(repo=_make_repo(Path(tmp)), profile="recommended", check=True)
            self.assertEqual((code, report["schema"], report["profile"]), (0, upgrade.UPGRADE_REPORT_SCHEMA, "recommended"))
            self.assertEqual((report["summary"]["created"], report["summary"]["updated"]), (0, 0))
            self.assertGreater(report["summary"]["unchanged"], 10)
            self.assertIn("code-mower.yml", report["preserved_customizations"])
            self.assertEqual(report["preserved_overrides"], [])

    def test_drifted_workflow_and_exec_permission_drift_apply_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            gate = repo / ".github/workflows/code-mower-gate.yml"
            missing_sh = repo / "tools/run_codex_audit_pr.sh"
            chmod_sh = repo / "tools/run_claude_audit_pr.sh"
            gate_drifted = gate.read_text(encoding="utf-8") + "\n# drifted-line\n"
            gate.write_text(gate_drifted, encoding="utf-8")
            missing_sh.unlink()
            os.chmod(chmod_sh, 0o644)

            check_report, check_code = upgrade.run_upgrade(repo=repo, profile="recommended", check=True)
            self.assertEqual((check_code, check_report["summary"]["updated"], check_report["summary"]["created"]), (1, 2, 1))
            check_text = upgrade.render_upgrade_text(check_report)
            self.assertIn("without --check", check_text)
            self.assertNotIn("run `code-mower upgrade` to apply", check_text)
            self.assertEqual((gate.read_text(encoding="utf-8"), missing_sh.exists(), stat.S_IMODE(chmod_sh.stat().st_mode) & 0o111), (gate_drifted, False, 0))

            dry_report, dry_code = upgrade.run_upgrade(repo=repo, profile="recommended", dry_run=True)
            by_path = {f["path"]: f for f in dry_report["files"]}
            self.assertEqual((dry_code, by_path[".github/workflows/code-mower-gate.yml"]["status"], by_path["tools/run_claude_audit_pr.sh"]["status"], by_path["tools/run_codex_audit_pr.sh"]["status"]), (0, "update", "update", "create"))
            self.assertFalse(missing_sh.exists())

            apply_report, apply_code = upgrade.run_upgrade(repo=repo, profile="recommended")
            self.assertEqual((apply_code, apply_report["summary"]["updated"], apply_report["summary"]["created"]), (0, 2, 1))
            self.assertNotEqual(stat.S_IMODE(missing_sh.stat().st_mode) & 0o111, 0)
            self.assertNotEqual(stat.S_IMODE(chmod_sh.stat().st_mode) & 0o111, 0)
            self.assertNotIn("# drifted-line", gate.read_text(encoding="utf-8"))

            second_report, second_code = upgrade.run_upgrade(repo=repo, profile="recommended")
            self.assertEqual((second_code, second_report["summary"]["created"], second_report["summary"]["updated"]), (0, 0, 0))

            # Updating existing files preserves restrictive POSIX permissions (0o600 stays 0o600;
            # 0o600 executable script becomes 0o700, never broadened to 0o755).
            os.chmod(gate, 0o600)
            gate.write_text(gate.read_text(encoding="utf-8") + "\n# drifted-600\n", encoding="utf-8")
            os.chmod(chmod_sh, 0o600)
            perm_r, perm_c = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual((perm_c, perm_r["summary"]["updated"]), (0, 2))
            self.assertEqual(stat.S_IMODE(gate.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(chmod_sh.stat().st_mode), 0o700)

            # Executable wrapper with partial execute bits (0o744) is detected as permission drift
            # (`--check` exits EXIT_DRIFT, apply repairs to 0o755), while restricted 0o700 stays 0o700.
            os.chmod(chmod_sh, 0o744)
            m744_chk, m744_chk_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((m744_chk_c, m744_chk["status"], m744_chk["summary"]["updated"]), (upgrade.EXIT_DRIFT, "drift", 1))
            m744_app, m744_app_c = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual((m744_app_c, stat.S_IMODE(chmod_sh.stat().st_mode)), (0, 0o755))
            os.chmod(chmod_sh, 0o700)
            m700_chk, m700_chk_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((m700_chk_c, m700_chk["summary"]["updated"], stat.S_IMODE(chmod_sh.stat().st_mode)), (0, 0, 0o700))
            os.chmod(chmod_sh, 0o755)

            # CRLF (\r\n) line-ending drift in managed executable scripts is detected by --check
            # and repaired back to LF (\n) on apply.
            lf_bytes = chmod_sh.read_bytes()
            chmod_sh.write_bytes(lf_bytes.replace(b"\n", b"\r\n"))
            crlf_chk_r, crlf_chk_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            crlf_by_path = {f["path"]: f["status"] for f in crlf_chk_r["files"]}
            self.assertEqual((crlf_chk_c, crlf_by_path["tools/run_claude_audit_pr.sh"]), (1, "update"))
            crlf_app_r, crlf_app_c = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual((crlf_app_c, crlf_app_r["summary"]["updated"]), (0, 1))
            self.assertNotIn(b"\r\n", chmod_sh.read_bytes())
            self.assertEqual(chmod_sh.read_bytes(), lf_bytes)
            crlf_clean_r, crlf_clean_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((crlf_clean_c, crlf_clean_r["summary"]["updated"]), (0, 0))

    def test_starter_data_create_only_and_custom_wrappers_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            corpus, packs = repo / "calibration-corpus.json", repo / "context-packs.json"
            wrapper = repo / "tools/code_mower"
            corpus.write_text('{"custom": true}\n', encoding="utf-8")
            packs.unlink()
            custom_wrapper = wrapper.read_text(encoding="utf-8") + "\n# local wrapper customization\n"
            wrapper.write_text(custom_wrapper, encoding="utf-8")

            report, code = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual(code, 0)
            by_path = {f["path"]: f["status"] for f in report["files"]}
            self.assertEqual((by_path["calibration-corpus.json"], by_path["context-packs.json"], by_path["tools/code_mower"]), ("preserved", "create", "preserved_custom"))
            self.assertEqual(corpus.read_text(encoding="utf-8"), '{"custom": true}\n')
            self.assertTrue(packs.is_file())
            self.assertEqual(wrapper.read_text(encoding="utf-8"), custom_wrapper)
            self.assertIn("--replace-wrappers", upgrade.render_upgrade_text(report))

            check_report, check_code = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((check_code, check_report["summary"]["preserved"]), (0, 2))

            rep_report, rep_code = upgrade.run_upgrade(repo=repo, profile="recommended", replace_wrappers=True, no_actionlint=True)
            self.assertEqual((rep_code, rep_report["summary"]["updated"]), (0, 1))
            self.assertNotIn("# local wrapper customization", wrapper.read_text(encoding="utf-8"))

            # Customized non-executable wrapper (including group-only exec 0o654 lacking owner +x)
            # fails --check, repairs owner +x on apply, and preserves custom contents.
            codex_sh = repo / "tools/run_codex_audit_pr.sh"
            custom_codex_sh = codex_sh.read_text(encoding="utf-8") + "\n# custom codex audit wrapper\n"
            codex_sh.write_text(custom_codex_sh, encoding="utf-8")
            os.chmod(codex_sh, 0o654)

            chmod_chk, chmod_chk_code = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            chk_by_path = {f["path"]: f for f in chmod_chk["files"]}
            self.assertEqual((chmod_chk_code, chk_by_path["tools/run_codex_audit_pr.sh"]["status"], chk_by_path["tools/run_codex_audit_pr.sh"].get("content_preserved")), (1, "chmod", True))
            self.assertEqual(stat.S_IMODE(codex_sh.stat().st_mode) & stat.S_IXUSR, 0)
            self.assertEqual(codex_sh.read_text(encoding="utf-8"), custom_codex_sh)

            chmod_apply, chmod_apply_code = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual((chmod_apply_code, chmod_apply["summary"]["updated"]), (0, 1))
            self.assertNotEqual(stat.S_IMODE(codex_sh.stat().st_mode) & stat.S_IXUSR, 0)
            self.assertEqual(codex_sh.read_text(encoding="utf-8"), custom_codex_sh)

            # Unmodified managed executable script with mode 0o654 (missing owner +x) is also caught & repaired.
            claude_sh = repo / "tools/run_claude_audit_pr.sh"
            os.chmod(claude_sh, 0o654)
            u_chk, u_chk_code = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((u_chk_code, u_chk["summary"]["updated"]), (1, 1))
            u_apply, u_apply_code = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual((u_apply_code, u_apply["summary"]["updated"]), (0, 1))
            self.assertNotEqual(stat.S_IMODE(claude_sh.stat().st_mode) & stat.S_IXUSR, 0)

            after_chk, after_chk_code = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            after_by_path = {f["path"]: f["status"] for f in after_chk["files"]}
            self.assertEqual((after_chk_code, after_by_path["tools/run_codex_audit_pr.sh"]), (0, "preserved_custom"))

            # Packaged Python runtime helpers under tools/ (e.g. tools/audit_labeler_lib.py,
            # tools/builder_lineage.py) ARE updated cleanly on upgrade rather than retained stale,
            # while customized tools/status_report.py (product-support-status-report) IS preserved
            # by default unless --replace-wrappers is passed.
            status_py = repo / "tools/status_report.py"
            custom_status_py = status_py.read_text(encoding="utf-8") + "\n# local status report customization\n"
            status_py.write_text(custom_status_py, encoding="utf-8")
            for helper_rel in ("tools/audit_labeler_lib.py", "tools/builder_lineage.py"):
                helper_path = repo / helper_rel
                helper_path.write_text(helper_path.read_text(encoding="utf-8") + "\n# outdated helper\n", encoding="utf-8")
            helper_r, helper_c = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            helper_by_path = {f["path"]: f["status"] for f in helper_r["files"]}
            self.assertEqual(
                (helper_c, helper_by_path["tools/audit_labeler_lib.py"], helper_by_path["tools/builder_lineage.py"], helper_by_path["tools/status_report.py"]),
                (0, "update", "update", "preserved_custom"),
            )
            self.assertNotIn("# outdated helper", (repo / "tools/audit_labeler_lib.py").read_text(encoding="utf-8"))
            self.assertNotIn("# outdated helper", (repo / "tools/builder_lineage.py").read_text(encoding="utf-8"))
            self.assertEqual(codex_sh.read_text(encoding="utf-8"), custom_codex_sh)
            self.assertEqual(status_py.read_text(encoding="utf-8"), custom_status_py)
            rep_st_r, rep_st_c = upgrade.run_upgrade(repo=repo, profile="recommended", replace_wrappers=True, no_actionlint=True)
            self.assertEqual(rep_st_c, 0)
            self.assertNotIn("# local status report customization", status_py.read_text(encoding="utf-8"))
            self.assertNotIn("# custom codex audit wrapper", codex_sh.read_text(encoding="utf-8"))

    def test_preserves_github_app_step_boundaries_pin_and_fails_closed_on_complex_step(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp), builders=("codex",))
            custom_ci = repo / ".github/workflows/my-ci.yml"
            custom_ci.write_text("name: My CI\non: push\n", encoding="utf-8")
            pin_file = repo / "tools/code_mower_standalone_pin.env"
            pin_file.write_text('CODE_MOWER_STANDALONE_REPO_URL="https://github.com/example/code-mower.git"\nCODE_MOWER_STANDALONE_REF="v1.7.0"\n', encoding="utf-8")
            gate = repo / ".github/workflows/code-mower-gate.yml"
            gate.write_text(gate.read_text(encoding="utf-8").replace(
                "          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n",
                "          app-id: ${{ secrets.CUSTOM_APP_ID }}\n          owner: example-org\n", 1,
            ).replace("          permission-statuses: write\n", "          permission-statuses: read\n          permission-checks: write\n", 1), encoding="utf-8")
            notify = repo / ".github/workflows/needs-owner-notify.yml"
            notify.write_text(notify.read_text(encoding="utf-8").replace(
                "    steps:\n",
                "    steps:\n      - name: Mint custom GitHub App token\n        id: app-token\n"
                "        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc\n"
                "        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n"
                "          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n\n", 1,
            ).replace(
                "GH_TOKEN: ${{ github.token }}",
                "GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}", 1,
            ), encoding="utf-8")

            r1, c1 = upgrade.run_upgrade(repo=repo, profile="recommended")
            self.assertEqual((c1, r1["builders"], r1["pin_ref"]), (0, ["codex"], "v1.7.0"))
            self.assertEqual(custom_ci.read_text(encoding="utf-8"), "name: My CI\non: push\n")
            gate_text = gate.read_text(encoding="utf-8")
            self.assertIn("app-id: ${{ secrets.CUSTOM_APP_ID }}", gate_text)
            self.assertIn("owner: example-org", gate_text)
            self.assertIn("permission-statuses: read", gate_text)
            self.assertIn("permission-checks: write", gate_text)
            self.assertIn("steps.app-token.outputs.token", notify.read_text(encoding="utf-8"))

            r2, c2 = upgrade.run_upgrade(repo=repo, profile="recommended")
            self.assertEqual((c2, r2["summary"]["updated"], r2["summary"]["created"]), (0, 0, 0))

            pr, pc = upgrade.run_upgrade(repo=repo, profile="recommended", pin="v1.8.0", no_actionlint=True)
            self.assertEqual((pc, pr["pin_ref"]), (0, "v1.8.0"))
            self.assertIn('CODE_MOWER_STANDALONE_REF="v1.8.0"', pin_file.read_text(encoding="utf-8"))

            pr_plus, pc_plus = upgrade.run_upgrade(repo=repo, profile="recommended", pin="v1.7.0+build.1", no_actionlint=True)
            self.assertEqual((pc_plus, pr_plus["pin_ref"]), (0, "v1.7.0+build.1"))
            self.assertIn('CODE_MOWER_STANDALONE_REF="v1.7.0+build.1"', pin_file.read_text(encoding="utf-8"))

            # Step injection must never splice into on.pull_request.paths or rewrite unrelated jobs.
            gen_wf = (
                "name: Shadow\non:\n  pull_request:\n    paths:\n      - \"tools/code_mower\"\n"
                "jobs:\n  one:\n    runs-on: ubuntu-latest\n    steps:\n      - name: Run one\n        run: echo ok\n        env:\n          GH_TOKEN: ${{ github.token }}\n"
                "  two:\n    runs-on: ubuntu-latest\n    steps:\n      - name: Run two\n        run: echo ok\n        env:\n          GH_TOKEN: ${{ github.token }}\n"
            )
            ex_wf = gen_wf.replace(
                "    steps:\n",
                "    steps:\n      - id: app-token\n        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc\n"
                "        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n", 1,
            ).replace(
                "GH_TOKEN: ${{ github.token }}",
                "GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}", 1,
            )
            merged, ok = upgrade._preserve_github_app_token_step(ex_wf, gen_wf, ".github/workflows/shadow.yml")
            self.assertTrue(ok)
            parsed = yaml.safe_load(merged)
            self.assertEqual(parsed[True]["pull_request"]["paths"], ["tools/code_mower"])
            self.assertIn("steps.app-token.outputs.token", parsed["jobs"]["one"]["steps"][1]["env"]["GH_TOKEN"])
            self.assertEqual(parsed["jobs"]["two"]["steps"][0]["env"]["GH_TOKEN"], "${{ github.token }}")

            # Unrecognized custom App token action fails closed instead of altering boundaries.
            gate.write_text(gate_text.replace("actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc", "tibdex/github-app-token@v2"), encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError):
                upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)

    def test_app_token_job_identity_matching_and_no_blank_line_after_checkout(self) -> None:
        token_step = (
            "      - id: app-token\n"
            "        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc\n"
            "        with:\n"
            "          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n"
            "          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n"
        )
        # (a) 2-job workflow where Job 2 (not Job 1) has the custom App token step,
        # AND generated checkout is immediately followed by the next step with NO blank line.
        gen_wf = (
            "name: Multi\n"
            "on: push\n"
            "jobs:\n"
            "  one:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: actions/checkout@v4\n"
            "      - name: First\n"
            "        env:\n"
            "          GH_TOKEN: ${{ github.token }}\n"
            "        run: echo one\n"
            "  two:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: actions/checkout@v4\n"
            "      - name: Second\n"
            "        env:\n"
            "          GH_TOKEN: ${{ github.token }}\n"
            "        run: echo two\n"
        )
        ex_job2 = gen_wf.replace(
            "      - name: Second\n        env:\n          GH_TOKEN: ${{ github.token }}\n",
            token_step + "      - name: Second\n        env:\n          GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}\n",
            1,
        )
        merged, ok = upgrade._preserve_github_app_token_step(ex_job2, gen_wf, ".github/workflows/multi.yml")
        self.assertTrue(ok)
        parsed = yaml.safe_load(merged)
        self.assertEqual([s.get("name") or s.get("uses") for s in parsed["jobs"]["one"]["steps"]], ["actions/checkout@v4", "First"])
        self.assertEqual(parsed["jobs"]["one"]["steps"][1]["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertEqual([s.get("id") or s.get("name") or s.get("uses") for s in parsed["jobs"]["two"]["steps"]], ["actions/checkout@v4", "app-token", "Second"])
        self.assertEqual(parsed["jobs"]["two"]["steps"][2]["run"], "echo two")
        self.assertEqual(parsed["jobs"]["two"]["steps"][2]["env"]["GH_TOKEN"], "${{ steps.app-token.outputs.token || github.token }}")
        # Re-running preservation on already-merged output is idempotent.
        merged_again, ok_again = upgrade._preserve_github_app_token_step(merged, gen_wf, ".github/workflows/multi.yml")
        self.assertTrue(ok_again)
        self.assertEqual(merged_again, merged)

        # Explicit `${{ github.token }}` selection inside an existing App-token job is preserved
        # verbatim (NEVER silently elevated to `steps.app-token.outputs.token`).
        ex_job2_explicit_gh = gen_wf.replace("      - name: Second\n", token_step + "      - name: Second\n", 1)
        merged_egh, ok_egh = upgrade._preserve_github_app_token_step(ex_job2_explicit_gh, gen_wf, ".github/workflows/multi.yml")
        self.assertTrue(ok_egh)
        parsed_egh = yaml.safe_load(merged_egh)
        self.assertEqual(parsed_egh["jobs"]["two"]["steps"][1]["id"], "app-token")
        self.assertEqual(parsed_egh["jobs"]["two"]["steps"][2]["env"]["GH_TOKEN"], "${{ github.token }}")

        # Auxiliary token bindings (DISPATCH_TOKEN / CODE_MOWER_GATE_AUTOMERGE_TOKEN) are also
        # preserved verbatim when inserting custom App-token steps into a non-App generated workflow.
        gen_aux = (
            "name: Aux\n"
            "on: push\n"
            "jobs:\n"
            "  deploy:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: actions/checkout@v4\n"
            "      - name: Publish\n"
            "        env:\n"
            "          GH_TOKEN: ${{ github.token }}\n"
            "          DISPATCH_TOKEN: ${{ secrets.DISPATCH_TOKEN }}\n"
            "          CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CODE_MOWER_GATE_AUTOMERGE_TOKEN }}\n"
            "        run: echo publish\n"
        )
        ex_aux = (
            "name: Aux\n"
            "on: push\n"
            "jobs:\n"
            "  deploy:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: actions/checkout@v4\n"
            + token_step
            + "      - name: Publish\n"
            "        env:\n"
            "          GH_TOKEN: ${{ steps.app-token.outputs.token }}\n"
            "          DISPATCH_TOKEN: ${{ secrets.ORG_DISPATCH_PAT }}\n"
            "          CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.ORG_AUTOMERGE_PAT }}\n"
            "        run: echo publish\n"
        )
        merged_aux, ok_aux = upgrade._preserve_github_app_token_step(ex_aux, gen_aux, ".github/workflows/aux.yml")
        self.assertTrue(ok_aux)
        parsed_aux = yaml.safe_load(merged_aux)
        aux_env = parsed_aux["jobs"]["deploy"]["steps"][2]["env"]
        self.assertEqual(aux_env["GH_TOKEN"], "${{ steps.app-token.outputs.token }}")
        self.assertEqual(aux_env["DISPATCH_TOKEN"], "${{ secrets.ORG_DISPATCH_PAT }}")
        self.assertEqual(aux_env["CODE_MOWER_GATE_AUTOMERGE_TOKEN"], "${{ secrets.ORG_AUTOMERGE_PAT }}")
        merged_aux_again, _ = upgrade._preserve_github_app_token_step(merged_aux, gen_aux, ".github/workflows/aux.yml")
        self.assertEqual(merged_aux_again, merged_aux)

        # Newly introduced generated step with token bindings keeps its template default while
        # existing steps preserve their custom bindings.
        gen_with_new = gen_aux + (
            "      - name: New audit step\n"
            "        env:\n"
            "          GH_TOKEN: ${{ github.token }}\n"
            "        run: echo new\n"
        )
        merged_new, ok_new = upgrade._preserve_github_app_token_step(ex_aux, gen_with_new, ".github/workflows/aux.yml")
        self.assertTrue(ok_new)
        parsed_new = yaml.safe_load(merged_new)
        self.assertEqual(parsed_new["jobs"]["deploy"]["steps"][2]["env"]["GH_TOKEN"], "${{ steps.app-token.outputs.token }}")
        self.assertEqual(parsed_new["jobs"]["deploy"]["steps"][3]["env"]["GH_TOKEN"], "${{ github.token }}")

        # Custom workflow-level (top-level `env:`) token bindings fail closed for manual review.
        ex_top_env = (
            "name: TopEnv\n"
            "on: push\n"
            "env:\n"
            "  GH_TOKEN: ${{ secrets.CUSTOM_TOP_TOKEN }}\n"
            "jobs:\n"
            "  deploy:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - name: Publish\n"
            "        run: echo ok\n"
        )
        gen_top_env = (
            "name: TopEnv\n"
            "on: push\n"
            "jobs:\n"
            "  deploy:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - name: Publish\n"
            "        run: echo ok\n"
        )
        with self.assertRaises(upgrade.UpgradeError) as top_ctx:
            upgrade._preserve_github_app_token_step(ex_top_env, gen_top_env, ".github/workflows/top.yml")
        self.assertIn("workflow-level", str(top_ctx.exception))

        # (b) Custom App token in an unmatched job fails closed rather than relocating credentials.
        ex_unmatched = (
            "name: Multi\n"
            "on: push\n"
            "jobs:\n"
            "  legacy:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            + token_step
            + "      - run: echo legacy\n"
        )
        with self.assertRaises(upgrade.UpgradeError):
            upgrade._preserve_github_app_token_step(ex_unmatched, gen_wf, ".github/workflows/multi.yml")

        # (c) Ambiguous duplicate job ID in target fails closed.
        gen_dup = gen_wf + (
            "  two:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: echo dup\n"
        )
        with self.assertRaises(upgrade.UpgradeError):
            upgrade._preserve_github_app_token_step(ex_job2, gen_dup, ".github/workflows/multi.yml")

        # App token step placed after a non-checkout setup step (e.g. actions/setup-python) or
        # referencing an earlier step's outputs (`steps.setup-creds.outputs.app_id`) fails closed
        # instead of being silently moved ahead of its dependency.
        gen_dep = (
            "name: Dep\non: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - uses: actions/checkout@v4\n"
            "      - uses: actions/setup-python@v5\n"
            "        with:\n          python-version: '3.12'\n"
            "      - name: Run\n        env:\n          GH_TOKEN: ${{ github.token }}\n        run: echo ok\n"
        )
        ex_after_py = (
            "name: Dep\non: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - uses: actions/checkout@v4\n"
            "      - uses: actions/setup-python@v5\n"
            "        with:\n          python-version: '3.12'\n"
            "      - id: app-token\n        uses: actions/create-github-app-token@v1\n"
            "        with:\n          app-id: ${{ vars.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n"
            "      - name: Run\n        env:\n          GH_TOKEN: ${{ steps.app-token.outputs.token }}\n        run: echo ok\n"
        )
        with self.assertRaises(upgrade.UpgradeError) as dep_pos_ctx:
            upgrade._preserve_github_app_token_step(ex_after_py, gen_dep, ".github/workflows/dep.yml")
        self.assertIn("ordering/dependencies", str(dep_pos_ctx.exception))
        ex_dep_out = (
            "name: Dep\non: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - uses: actions/checkout@v4\n"
            "      - id: app-token\n        uses: actions/create-github-app-token@v1\n"
            "        with:\n          app-id: ${{ steps.setup-creds.outputs.app_id }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n"
            "      - name: Run\n        env:\n          GH_TOKEN: ${{ steps.app-token.outputs.token }}\n        run: echo ok\n"
        )
        with self.assertRaises(upgrade.UpgradeError) as dep_ref_ctx:
            upgrade._preserve_github_app_token_step(ex_dep_out, gen_dep, ".github/workflows/dep.yml")
        self.assertIn("setup-creds", str(dep_ref_ctx.exception))

        # (d) Mixed-token job: rewrites ONLY steps that used the App token and preserves
        # steps intentionally keeping github.token; fails closed if a step cannot match.
        gen_mixed = (
            "name: Mixed\n"
            "on: push\n"
            "jobs:\n"
            "  deploy:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: actions/checkout@v4\n"
            "      - name: Post with app\n"
            "        env:\n"
            "          GH_TOKEN: ${{ github.token }}\n"
            "        run: echo app\n"
            "      - name: Read default\n"
            "        env:\n"
            "          GH_TOKEN: ${{ github.token }}\n"
            "        run: echo default\n"
        )
        ex_mixed = (
            "name: Mixed\n"
            "on: push\n"
            "jobs:\n"
            "  deploy:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: actions/checkout@v4\n"
            + token_step
            + "      - name: Post with app\n"
            "        env:\n"
            "          GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}\n"
            "        run: echo app\n"
            "      - name: Read default\n"
            "        env:\n"
            "          GH_TOKEN: ${{ github.token }}\n"
            "        run: echo default\n"
        )
        merged_mixed, ok_mixed = upgrade._preserve_github_app_token_step(ex_mixed, gen_mixed, ".github/workflows/mixed.yml")
        self.assertTrue(ok_mixed)
        parsed_mixed = yaml.safe_load(merged_mixed)
        self.assertEqual(parsed_mixed["jobs"]["deploy"]["steps"][2]["env"]["GH_TOKEN"], "${{ steps.app-token.outputs.token || github.token }}")
        self.assertEqual(parsed_mixed["jobs"]["deploy"]["steps"][3]["env"]["GH_TOKEN"], "${{ github.token }}")
        merged_mixed_again, _ = upgrade._preserve_github_app_token_step(merged_mixed, gen_mixed, ".github/workflows/mixed.yml")
        self.assertEqual(merged_mixed_again, merged_mixed)

        # Single-quoted '${{ github.token }}' and double-quoted "${{ github.token }}"
        # are recognized identically to unquoted ${{ github.token }}.
        for quoted_tok in ("'${{ github.token }}'", '"${{ github.token }}"'):
            ex_mixed_q = ex_mixed.replace("GH_TOKEN: ${{ github.token }}", f"GH_TOKEN: {quoted_tok}", 1)
            merged_mq, ok_mq = upgrade._preserve_github_app_token_step(ex_mixed_q, gen_mixed, ".github/workflows/mixed.yml")
            self.assertTrue(ok_mq)
            parsed_mq = yaml.safe_load(merged_mq)
            self.assertEqual(parsed_mq["jobs"]["deploy"]["steps"][2]["env"]["GH_TOKEN"], "${{ steps.app-token.outputs.token || github.token }}")
            self.assertEqual(parsed_mq["jobs"]["deploy"]["steps"][3]["env"]["GH_TOKEN"], "${{ github.token }}")

        # Unmatched renamed step in mixed-token job fails closed.
        gen_mixed_renamed = gen_mixed.replace("name: Post with app", "name: Post renamed", 1)
        with self.assertRaises(upgrade.UpgradeError):
            upgrade._preserve_github_app_token_step(ex_mixed, gen_mixed_renamed, ".github/workflows/mixed.yml")

        # Unnamed step in mixed-token job fails closed.
        gen_mixed_unnamed = gen_mixed.replace("      - name: Read default\n        env:", "      - env:", 1)
        with self.assertRaises(upgrade.UpgradeError):
            upgrade._preserve_github_app_token_step(ex_mixed, gen_mixed_unnamed, ".github/workflows/mixed.yml")

        # (e) Both existing and generated jobs define an App token step, and existing
        # intentionally customized one step to github.token alone -> preserved verbatim;
        # unmatched step fails closed.
        gen_both_app = (
            "name: DualApp\n"
            "on: push\n"
            "jobs:\n"
            "  gate:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            + token_step
            + "      - name: Clear stale\n"
            "        env:\n"
            "          GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}\n"
            "        run: echo clear\n"
            "      - name: Publish gate\n"
            "        env:\n"
            "          GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}\n"
            "        run: echo publish\n"
        )
        ex_both_app = gen_both_app.replace(
            "          GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}\n        run: echo clear",
            "          GH_TOKEN: ${{ github.token }}\n        run: echo clear",
            1,
        )
        merged_both, ok_both = upgrade._preserve_github_app_token_step(ex_both_app, gen_both_app, ".github/workflows/dual.yml")
        self.assertTrue(ok_both)
        parsed_both = yaml.safe_load(merged_both)
        self.assertEqual(parsed_both["jobs"]["gate"]["steps"][1]["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertEqual(parsed_both["jobs"]["gate"]["steps"][2]["env"]["GH_TOKEN"], "${{ steps.app-token.outputs.token || github.token }}")
        merged_both_again, _ = upgrade._preserve_github_app_token_step(merged_both, gen_both_app, ".github/workflows/dual.yml")
        self.assertEqual(merged_both_again, merged_both)
        ex_both_quoted = gen_both_app.replace(
            "          GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}\n        run: echo clear",
            "          GH_TOKEN: '${{ github.token }}'\n        run: echo clear",
            1,
        )
        merged_bq, ok_bq = upgrade._preserve_github_app_token_step(ex_both_quoted, gen_both_app, ".github/workflows/dual.yml")
        self.assertTrue(ok_bq)
        self.assertEqual(yaml.safe_load(merged_bq)["jobs"]["gate"]["steps"][1]["env"]["GH_TOKEN"], "${{ github.token }}")

        # Explicit no-fallback App-token binding (`${{ steps.app-token.outputs.token }}`)
        # is preserved verbatim without adding `|| github.token` in both dual-App and injected jobs.
        ex_no_fb_dual = gen_both_app.replace(
            "GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}",
            "GH_TOKEN: ${{ steps.app-token.outputs.token }}",
            1,
        )
        merged_nfd, ok_nfd = upgrade._preserve_github_app_token_step(ex_no_fb_dual, gen_both_app, ".github/workflows/dual.yml")
        self.assertTrue(ok_nfd)
        parsed_nfd = yaml.safe_load(merged_nfd)
        self.assertEqual(parsed_nfd["jobs"]["gate"]["steps"][1]["env"]["GH_TOKEN"], "${{ steps.app-token.outputs.token }}")
        self.assertEqual(parsed_nfd["jobs"]["gate"]["steps"][2]["env"]["GH_TOKEN"], "${{ steps.app-token.outputs.token || github.token }}")
        ex_no_fb_mixed = ex_mixed.replace(
            "GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}",
            "GH_TOKEN: ${{ steps.app-token.outputs.token }}",
            1,
        )
        merged_nfm, ok_nfm = upgrade._preserve_github_app_token_step(ex_no_fb_mixed, gen_mixed, ".github/workflows/mixed.yml")
        self.assertTrue(ok_nfm)
        parsed_nfm = yaml.safe_load(merged_nfm)
        self.assertEqual(parsed_nfm["jobs"]["deploy"]["steps"][2]["env"]["GH_TOKEN"], "${{ steps.app-token.outputs.token }}")
        self.assertEqual(parsed_nfm["jobs"]["deploy"]["steps"][3]["env"]["GH_TOKEN"], "${{ github.token }}")

        # Custom repository-specific secret token expressions (e.g. secrets.CUSTOM_BOT_TOKEN)
        # are preserved verbatim instead of silently overwritten by the generated App token.
        ex_custom_secret = gen_both_app.replace(
            "GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}",
            "GH_TOKEN: ${{ secrets.CUSTOM_BOT_TOKEN }}",
            1,
        )
        merged_cs, ok_cs = upgrade._preserve_github_app_token_step(ex_custom_secret, gen_both_app, ".github/workflows/dual.yml")
        self.assertTrue(ok_cs)
        parsed_cs = yaml.safe_load(merged_cs)
        self.assertEqual(parsed_cs["jobs"]["gate"]["steps"][1]["env"]["GH_TOKEN"], "${{ secrets.CUSTOM_BOT_TOKEN }}")
        self.assertEqual(parsed_cs["jobs"]["gate"]["steps"][2]["env"]["GH_TOKEN"], "${{ steps.app-token.outputs.token || github.token }}")
        merged_cs_again, _ = upgrade._preserve_github_app_token_step(merged_cs, gen_both_app, ".github/workflows/dual.yml")
        self.assertEqual(merged_cs_again, merged_cs)
        with self.assertRaises(upgrade.UpgradeError):
            upgrade._preserve_github_app_token_step(
                ex_custom_secret,
                gen_both_app.replace("name: Clear stale", "name: Renamed clear", 1),
                ".github/workflows/dual.yml",
            )

        # Custom CODE_MOWER_GATE_AUTOMERGE_TOKEN (and DISPATCH_TOKEN) bindings alongside GH_TOKEN
        # are preserved verbatim without reverting to the template default expression.
        gen_automerge = gen_both_app.replace(
            "        run: echo publish\n",
            "          CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CODE_MOWER_GATE_AUTOMERGE_TOKEN || secrets.DISPATCH_TOKEN || '' }}\n"
            "        run: echo publish\n",
            1,
        )
        ex_automerge = gen_automerge.replace(
            "CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CODE_MOWER_GATE_AUTOMERGE_TOKEN || secrets.DISPATCH_TOKEN || '' }}",
            "CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.ORG_AUTOMERGE_PAT }}",
            1,
        )
        merged_am, ok_am = upgrade._preserve_github_app_token_step(ex_automerge, gen_automerge, ".github/workflows/dual.yml")
        self.assertTrue(ok_am)
        parsed_am = yaml.safe_load(merged_am)
        self.assertEqual(parsed_am["jobs"]["gate"]["steps"][2]["env"]["CODE_MOWER_GATE_AUTOMERGE_TOKEN"], "${{ secrets.ORG_AUTOMERGE_PAT }}")
        self.assertEqual(parsed_am["jobs"]["gate"]["steps"][2]["env"]["GH_TOKEN"], "${{ steps.app-token.outputs.token || github.token }}")
        merged_am_again, _ = upgrade._preserve_github_app_token_step(merged_am, gen_automerge, ".github/workflows/dual.yml")
        self.assertEqual(merged_am_again, merged_am)

        # Swapping custom DISPATCH_TOKEN bindings between two steps is preserved per step
        # (never lost by comparing unordered value sets).
        gen_swap = (
            "name: Swap\n"
            "on: push\n"
            "jobs:\n"
            "  gate:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            + token_step
            + "      - id: alpha\n"
            "        name: Step Alpha\n"
            "        env:\n"
            "          DISPATCH_TOKEN: ${{ secrets.TOKEN_A }}\n"
            "        run: echo a\n"
            "      - id: beta\n"
            "        name: Step Beta\n"
            "        env:\n"
            "          DISPATCH_TOKEN: ${{ secrets.TOKEN_B }}\n"
            "        run: echo b\n"
        )
        ex_swap = (
            "name: Swap\n"
            "on: push\n"
            "jobs:\n"
            "  gate:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            + token_step
            + "      - id: alpha\n"
            "        name: Step Alpha\n"
            "        env:\n"
            "          DISPATCH_TOKEN: ${{ secrets.TOKEN_B }}\n"
            "        run: echo a\n"
            "      - id: beta\n"
            "        name: Step Beta\n"
            "        env:\n"
            "          DISPATCH_TOKEN: ${{ secrets.TOKEN_A }}\n"
            "        run: echo b\n"
        )
        merged_sw, ok_sw = upgrade._preserve_github_app_token_step(ex_swap, gen_swap, ".github/workflows/swap.yml")
        self.assertTrue(ok_sw)
        parsed_sw = yaml.safe_load(merged_sw)
        self.assertEqual(parsed_sw["jobs"]["gate"]["steps"][1]["env"]["DISPATCH_TOKEN"], "${{ secrets.TOKEN_B }}")
        self.assertEqual(parsed_sw["jobs"]["gate"]["steps"][2]["env"]["DISPATCH_TOKEN"], "${{ secrets.TOKEN_A }}")
        merged_sw_again, _ = upgrade._preserve_github_app_token_step(merged_sw, gen_swap, ".github/workflows/swap.yml")
        self.assertEqual(merged_sw_again, merged_sw)

        # Non-App workflows (both job-level like dispatch-lanes.yml and step-level) preserve
        # custom GH_TOKEN / DISPATCH_TOKEN bindings verbatim.
        with tempfile.TemporaryDirectory() as tmp:
            non_app_repo = _make_repo(Path(tmp), "non_app", builders=("codex",))
            disp = non_app_repo / ".github/workflows/dispatch-lanes.yml"
            disp_custom = disp.read_text(encoding="utf-8").replace(
                "GH_TOKEN: ${{ secrets.DISPATCH_TOKEN || '' }}",
                "GH_TOKEN: ${{ secrets.CUSTOM_ORG_DISPATCH_TOKEN }}",
                1,
            ) + "\n# drifted\n"
            disp.write_text(disp_custom, encoding="utf-8")
            notify = non_app_repo / ".github/workflows/needs-owner-notify.yml"
            notify_custom = notify.read_text(encoding="utf-8").replace(
                "GH_TOKEN: ${{ github.token }}",
                "GH_TOKEN: ${{ secrets.CUSTOM_NOTIFY_TOKEN }}",
                1,
            ) + "\n# drifted\n"
            notify.write_text(notify_custom, encoding="utf-8")
            na_r, na_c = upgrade.run_upgrade(repo=non_app_repo, profile="recommended", no_actionlint=True)
            self.assertEqual(na_c, 0)
            self.assertIn("GH_TOKEN: ${{ secrets.CUSTOM_ORG_DISPATCH_TOKEN }}", disp.read_text(encoding="utf-8"))
            self.assertNotIn("# drifted", disp.read_text(encoding="utf-8"))
            self.assertIn("GH_TOKEN: ${{ secrets.CUSTOM_NOTIFY_TOKEN }}", notify.read_text(encoding="utf-8"))
            self.assertNotIn("# drifted", notify.read_text(encoding="utf-8"))
            na_r2, na_c2 = upgrade.run_upgrade(repo=non_app_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((na_c2, na_r2["summary"]["updated"]), (0, 0))
        with self.assertRaises(upgrade.UpgradeError):
            upgrade._preserve_github_app_token_step(
                ex_both_app,
                gen_both_app.replace("name: Clear stale", "name: Reset stale", 1),
                ".github/workflows/dual.yml",
            )

        # (f) App token step starting with `- uses: actions/create-github-app-token@...`
        # preserves the leading `- ` sequence marker when upgrading the action ref.
        ex_dash_uses = (
            "name: DualApp\n"
            "on: push\n"
            "jobs:\n"
            "  gate:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: actions/create-github-app-token@0000000000000000000000000000000000000000\n"
            "        id: app-token\n"
            "        with:\n"
            "          app-id: ${{ secrets.CUSTOM_APP_ID }}\n"
            "          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n"
            "      - name: Clear stale\n"
            "        env:\n"
            "          GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}\n"
            "        run: echo clear\n"
            "      - name: Publish gate\n"
            "        env:\n"
            "          GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}\n"
            "        run: echo publish\n"
        )
        merged_du, ok_du = upgrade._preserve_github_app_token_step(ex_dash_uses, gen_both_app, ".github/workflows/dual.yml")
        self.assertTrue(ok_du)
        parsed_du = yaml.safe_load(merged_du)
        self.assertEqual(parsed_du["jobs"]["gate"]["steps"][0]["uses"], "actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc")
        self.assertEqual(parsed_du["jobs"]["gate"]["steps"][0]["with"]["app-id"], "${{ secrets.CUSTOM_APP_ID }}")
        merged_du_again, _ = upgrade._preserve_github_app_token_step(merged_du, gen_both_app, ".github/workflows/dual.yml")
        self.assertEqual(merged_du_again, merged_du)

    def test_standalone_repo_url_ssh_and_scp_preserved_and_invalid_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            pin_file = repo / "tools/code_mower_standalone_pin.env"
            for safe_url in (
                "ssh://git@github.com/example/code-mower.git",
                "git@github.com:example/code-mower.git",
            ):
                pin_file.write_text(
                    f'CODE_MOWER_STANDALONE_REPO_URL="{safe_url}"\n'
                    'CODE_MOWER_STANDALONE_REF="v1.7.0"\n',
                    encoding="utf-8",
                )
                r1, c1 = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertEqual((c1, r1["pin_ref"]), (0, "v1.7.0"))
                self.assertIn("standalone_pin", r1["preserved_customizations"])
                self.assertIn(f'CODE_MOWER_STANDALONE_REPO_URL="{safe_url}"', pin_file.read_text(encoding="utf-8"))
                r2, c2 = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
                self.assertEqual((c2, r2["summary"]["updated"]), (0, 0))

            for bad_line in (
                'CODE_MOWER_STANDALONE_REPO_URL="http://github.com/example/code-mower.git"',
                'CODE_MOWER_STANDALONE_REPO_URL="https://github.com/example/code-mower.git; rm -rf /"',
                'CODE_MOWER_STANDALONE_REPO_URL="ssh://-oProxyCommand=evil/org/repo.git"',
                'CODE_MOWER_STANDALONE_REPO_URL="https://github.com/example/code-mower.git$(id)"',
                'CODE_MOWER_STANDALONE_REPO_URL="https://github.com/example/code-mower.git',
                'CODE_MOWER_STANDALONE_REPO_URL="file:///tmp/local-code-mower"',
            ):
                bad_content = f'{bad_line}\nCODE_MOWER_STANDALONE_REF="v1.7.0"\n'
                pin_file.write_text(bad_content, encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError, msg=bad_line):
                    upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertEqual(pin_file.read_text(encoding="utf-8"), bad_content)

            # Local CODE_MOWER_STANDALONE_SOURCE_DIR and other CODE_MOWER_STANDALONE_* settings are preserved.
            pin_file.write_text(
                'CODE_MOWER_STANDALONE_REPO_URL="https://github.com/example/code-mower.git"\n'
                'CODE_MOWER_STANDALONE_REF="v1.7.0"\n'
                'CODE_MOWER_STANDALONE_SOURCE_DIR="/opt/code-mower-src"\n'
                'CODE_MOWER_STANDALONE_CHECKOUT_LOCK_STALE_SECONDS="60"\n',
                encoding="utf-8",
            )
            r_src, c_src = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual(c_src, 0)
            self.assertIn("standalone_pin", r_src["preserved_customizations"])
            pin_after = pin_file.read_text(encoding="utf-8")
            self.assertIn('CODE_MOWER_STANDALONE_SOURCE_DIR="/opt/code-mower-src"', pin_after)
            self.assertIn('CODE_MOWER_STANDALONE_CHECKOUT_LOCK_STALE_SECONDS="60"', pin_after)
            r_src2, c_src2 = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((c_src2, r_src2["summary"]["updated"]), (0, 0))

            bad_src = (
                'CODE_MOWER_STANDALONE_REPO_URL="https://github.com/example/code-mower.git"\n'
                'CODE_MOWER_STANDALONE_REF="v1.7.0"\n'
                'CODE_MOWER_STANDALONE_SOURCE_DIR="/opt/src$(id)"\n'
            )
            pin_file.write_text(bad_src, encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError):
                upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual(pin_file.read_text(encoding="utf-8"), bad_src)

            # Rejected URLs containing credentials must never leak raw secrets into stderr or JSON output.
            cred_url = "https://user:secret_tok@example.com/repo.git;bad"
            pin_file.write_text(
                f'CODE_MOWER_STANDALONE_REPO_URL="{cred_url}"\nCODE_MOWER_STANDALONE_REF="v1.7.0"\n',
                encoding="utf-8",
            )
            err_buf, json_buf = io.StringIO(), io.StringIO()
            with redirect_stderr(err_buf):
                self.assertEqual(cli.main(["upgrade", "--repo", str(repo), "--profile", "recommended", "--no-actionlint"]), 2)
            self.assertNotIn("secret_tok", err_buf.getvalue())
            with redirect_stdout(json_buf):
                self.assertEqual(cli.main(["upgrade", "--repo", str(repo), "--profile", "recommended", "--json", "--no-actionlint"]), 2)
            self.assertNotIn("secret_tok", json_buf.getvalue())

            # Malformed quoting or conflicting duplicate CODE_MOWER_STANDALONE_REF assignments fail closed.
            for bad_ref_file in (
                'CODE_MOWER_STANDALONE_REPO_URL="https://github.com/example/code-mower.git"\nCODE_MOWER_STANDALONE_REF="v1.7.0\n',
                'CODE_MOWER_STANDALONE_REPO_URL="https://github.com/example/code-mower.git"\nCODE_MOWER_STANDALONE_REF="v1.7.0"\nCODE_MOWER_STANDALONE_REF="v1.8.0"\n',
            ):
                pin_file.write_text(bad_ref_file, encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError):
                    upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)

            # A workflow-local CODE_MOWER_STANDALONE_SOURCE_DIR is NEVER silently promoted into a
            # newly created shared pin file when the pin file is absent (both with PyYAML and under
            # pure-stdlib fallback).
            pin_file.unlink()
            shadow_wf = repo / ".github/workflows/standalone-shadow.yml"
            shadow_with_src = (
                "name: Shadow\n"
                "on: workflow_dispatch\n"
                "env:\n"
                '  CODE_MOWER_STANDALONE_REPO_URL: "ssh://git@github.com/org/code-mower-mirror.git"\n'
                '  CODE_MOWER_STANDALONE_REF: "v1.9.0+build.2"\n'
                '  CODE_MOWER_STANDALONE_SOURCE_DIR: "/opt/recovered-src"\n'
                "jobs:\n"
                "  run:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: echo ok\n"
            )
            shadow_wf.write_text(shadow_with_src, encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as absent_src_ctx:
                upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertIn("CODE_MOWER_STANDALONE_SOURCE_DIR", str(absent_src_ctx.exception))
            self.assertIn("cannot be promoted", str(absent_src_ctx.exception))
            with patch.dict(sys.modules, {"yaml": None}), self.assertRaises(upgrade.UpgradeError) as absent_src_ny_ctx:
                upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertIn("CODE_MOWER_STANDALONE_SOURCE_DIR", str(absent_src_ny_ctx.exception))
            self.assertFalse(pin_file.exists())

            # Recover reviewed pin ref and CODE_MOWER_STANDALONE_REPO_URL from workflow YAML `env:`
            # when the pin file is missing, without PyYAML.
            shadow_wf.write_text(
                "name: Shadow\n"
                "on: workflow_dispatch\n"
                "env:\n"
                '  CODE_MOWER_STANDALONE_REPO_URL: "ssh://git@github.com/org/code-mower-mirror.git"\n'
                '  CODE_MOWER_STANDALONE_REF: "v1.9.0+build.2"\n'
                "jobs:\n"
                "  run:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: echo ok\n",
                encoding="utf-8",
            )
            with patch.dict(sys.modules, {"yaml": None}):
                rec_r, rec_c = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual((rec_c, rec_r["pin_ref"]), (0, "v1.9.0+build.2"))
            self.assertIn("standalone_pin", rec_r["preserved_customizations"])
            recovered_pin = pin_file.read_text(encoding="utf-8")
            self.assertIn('CODE_MOWER_STANDALONE_REPO_URL="ssh://git@github.com/org/code-mower-mirror.git"', recovered_pin)
            self.assertIn('CODE_MOWER_STANDALONE_REF="v1.9.0+build.2"', recovered_pin)

            # Restore shadow_wf with CODE_MOWER_STANDALONE_SOURCE_DIR to verify conflict checks and
            # preservation when pin_file ALREADY declares CODE_MOWER_STANDALONE_SOURCE_DIR.
            shadow_wf.write_text(shadow_with_src, encoding="utf-8")

            # Conflicting workflow vs pin-file settings (REPO_URL, REF, SOURCE_DIR) fail closed
            # even when pin_file has concrete values or --pin is supplied.
            pin_file.write_text(
                'CODE_MOWER_STANDALONE_REPO_URL="https://github.com/example/code-mower.git"\n'
                'CODE_MOWER_STANDALONE_REF="v1.9.0+build.2"\n'
                'CODE_MOWER_STANDALONE_SOURCE_DIR="/opt/recovered-src"\n',
                encoding="utf-8",
            )
            with self.assertRaises(upgrade.UpgradeError) as wf_pin_url_ctx:
                upgrade.run_upgrade(repo=repo, profile="recommended", pin="v1.9.1", no_actionlint=True)
            self.assertIn("CODE_MOWER_STANDALONE_REPO_URL", str(wf_pin_url_ctx.exception))

            pin_file.write_text(
                'CODE_MOWER_STANDALONE_REPO_URL="ssh://git@github.com/org/code-mower-mirror.git"\n'
                'CODE_MOWER_STANDALONE_REF="v1.7.0"\n'
                'CODE_MOWER_STANDALONE_SOURCE_DIR="/opt/recovered-src"\n',
                encoding="utf-8",
            )
            with self.assertRaises(upgrade.UpgradeError) as wf_pin_ref_ctx:
                upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertIn("CODE_MOWER_STANDALONE_REF", str(wf_pin_ref_ctx.exception))
            with self.assertRaises(upgrade.UpgradeError) as wf_pin_ref_arg_ctx:
                upgrade.run_upgrade(repo=repo, profile="recommended", pin="v1.9.1", no_actionlint=True)
            self.assertIn("CODE_MOWER_STANDALONE_REF", str(wf_pin_ref_arg_ctx.exception))

            pin_file.write_text(
                'CODE_MOWER_STANDALONE_REPO_URL="ssh://git@github.com/org/code-mower-mirror.git"\n'
                'CODE_MOWER_STANDALONE_REF="v1.9.0+build.2"\n'
                'CODE_MOWER_STANDALONE_SOURCE_DIR="/opt/other-src"\n',
                encoding="utf-8",
            )
            with self.assertRaises(upgrade.UpgradeError) as wf_pin_src_ctx:
                upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertIn("CODE_MOWER_STANDALONE_SOURCE_DIR", str(wf_pin_src_ctx.exception))

            # A workflow-local CODE_MOWER_STANDALONE_SOURCE_DIR is NOT silently promoted to the
            # repo-wide pin file when the pin file already exists without it.
            pin_file.write_text(
                'CODE_MOWER_STANDALONE_REPO_URL="ssh://git@github.com/org/code-mower-mirror.git"\n'
                'CODE_MOWER_STANDALONE_REF="v1.9.0+build.2"\n',
                encoding="utf-8",
            )
            with self.assertRaises(upgrade.UpgradeError) as promo_pin_ctx:
                upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertIn("cannot be promoted", str(promo_pin_ctx.exception))

            # Nor is CODE_MOWER_STANDALONE_SOURCE_DIR promoted when only a subset of workflows sets it.
            pin_file.unlink()
            conflict_wf = repo / ".github/workflows/standalone-shadow-b.yml"
            conflict_wf.write_text(
                "name: Shadow B\n"
                "on: workflow_dispatch\n"
                "env:\n"
                '  CODE_MOWER_STANDALONE_REF: "v1.9.0+build.2"\n'
                "jobs:\n"
                "  run:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: echo ok\n",
                encoding="utf-8",
            )
            with self.assertRaises(upgrade.UpgradeError) as promo_sub_ctx:
                upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertIn("cannot be promoted", str(promo_sub_ctx.exception))

            # Conflicting concrete CODE_MOWER_STANDALONE_REF or CODE_MOWER_STANDALONE_REPO_URL values
            # across workflows fail closed.
            shadow_wf.write_text(
                "name: Shadow\n"
                "on: workflow_dispatch\n"
                "env:\n"
                '  CODE_MOWER_STANDALONE_REPO_URL: "ssh://git@github.com/org/code-mower-mirror.git"\n'
                '  CODE_MOWER_STANDALONE_REF: "v1.9.0+build.2"\n'
                "jobs:\n"
                "  run:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: echo ok\n",
                encoding="utf-8",
            )
            conflict_wf.write_text(
                "name: Shadow B\n"
                "on: workflow_dispatch\n"
                "env:\n"
                '  CODE_MOWER_STANDALONE_REPO_URL: "https://github.com/other/code-mower.git"\n'
                '  CODE_MOWER_STANDALONE_REF: "v1.9.0+build.2"\n'
                "jobs:\n"
                "  run:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: echo ok\n",
                encoding="utf-8",
            )
            with self.assertRaises(upgrade.UpgradeError) as conf_url_ctx:
                upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertIn("CODE_MOWER_STANDALONE_REPO_URL", str(conf_url_ctx.exception))

            conflict_wf.write_text(
                "name: Shadow B\n"
                "on: workflow_dispatch\n"
                "env:\n"
                '  CODE_MOWER_STANDALONE_REF: "v2.0.0"\n'
                "jobs:\n"
                "  run:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: echo ok\n",
                encoding="utf-8",
            )
            with self.assertRaises(upgrade.UpgradeError) as conf_ctx:
                upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertIn("--pin", str(conf_ctx.exception))
            # Unmanaged workflow holding a conflicting ref still fails closed even when --pin is passed,
            # preventing an upgrade that would immediately fail the next --check.
            with self.assertRaises(upgrade.UpgradeError) as unm_pin_ctx:
                upgrade.run_upgrade(repo=repo, profile="recommended", pin="v2.0.0", no_actionlint=True)
            self.assertIn("unmanaged workflow", str(unm_pin_ctx.exception))
            self.assertIn("standalone-shadow.yml", str(unm_pin_ctx.exception))

            # When current pin is v1.6.2 and an unmanaged workflow already pins the explicit
            # target --pin ref (e.g. v1.7.0), upgrading with --pin v1.7.0 succeeds cleanly and
            # passes the subsequent --check, while a conflicting third --pin (e.g. v1.8.0) still
            # fails closed.
            shadow_wf.unlink()
            pin_file.write_text('CODE_MOWER_STANDALONE_REF="v1.6.2"\n', encoding="utf-8")
            conflict_wf.write_text(
                "name: Shadow B\n"
                "on: workflow_dispatch\n"
                "env:\n"
                '  CODE_MOWER_STANDALONE_REF: "v1.7.0"\n'
                "jobs:\n"
                "  run:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: echo ok\n",
                encoding="utf-8",
            )
            with self.assertRaises(upgrade.UpgradeError):
                upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            with self.assertRaises(upgrade.UpgradeError) as third_pin_ctx:
                upgrade.run_upgrade(repo=repo, profile="recommended", pin="v1.8.0", no_actionlint=True)
            self.assertIn("unmanaged workflow", str(third_pin_ctx.exception))
            match_unm_r, match_unm_c = upgrade.run_upgrade(repo=repo, profile="recommended", pin="v1.7.0", no_actionlint=True)
            self.assertEqual((match_unm_c, match_unm_r["pin_ref"]), (0, "v1.7.0"))
            self.assertIn('CODE_MOWER_STANDALONE_REF="v1.7.0"', pin_file.read_text(encoding="utf-8"))
            match_chk_r, match_chk_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((match_chk_c, match_chk_r["summary"]["updated"]), (0, 0))
            pin_file.unlink()
            conflict_wf.unlink()

            # Explicit --pin resolves ref conflicts across MANAGED workflows cleanly (preserving
            # non-conflicting URL) and the immediately following --check passes with zero drift.
            wf_a = repo / ".github/workflows/needs-owner-notify.yml"
            wf_b = repo / ".github/workflows/weekly-status.yml"
            wf_a.write_text(
                wf_a.read_text(encoding="utf-8").replace(
                    "env:\n",
                    'env:\n  CODE_MOWER_STANDALONE_REPO_URL: "ssh://git@github.com/org/code-mower-mirror.git"\n  CODE_MOWER_STANDALONE_REF: "v1.9.0+build.2"\n',
                    1,
                ),
                encoding="utf-8",
            )
            wf_b.write_text(
                wf_b.read_text(encoding="utf-8").replace(
                    "env:\n",
                    'env:\n  CODE_MOWER_STANDALONE_REF: "v2.0.0"\n',
                    1,
                ),
                encoding="utf-8",
            )
            with self.assertRaises(upgrade.UpgradeError) as mgd_conf_ctx:
                upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertIn("--pin", str(mgd_conf_ctx.exception))
            res_r, res_c = upgrade.run_upgrade(repo=repo, profile="recommended", pin="v2.0.0", no_actionlint=True)
            self.assertEqual((res_c, res_r["pin_ref"]), (0, "v2.0.0"))
            self.assertIn('CODE_MOWER_STANDALONE_REPO_URL="ssh://git@github.com/org/code-mower-mirror.git"', pin_file.read_text(encoding="utf-8"))
            res_chk, res_chk_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((res_chk_c, res_chk["summary"]["updated"], res_chk["summary"]["created"]), (0, 0, 0))

            # Expression-based standalone settings (${{ vars.* }}) in managed workflows fail closed
            # (both with PyYAML and under pure-stdlib fallback) rather than being silently overwritten.
            wf_a_clean = wf_a.read_text(encoding="utf-8")
            for expr_key, expr_val in (
                ("CODE_MOWER_STANDALONE_REF", "${{ vars.CODE_MOWER_REF }}"),
                ("CODE_MOWER_STANDALONE_REPO_URL", "${{ vars.CODE_MOWER_REPO_URL }}"),
                ("CODE_MOWER_STANDALONE_SOURCE_DIR", "${{ vars.CODE_MOWER_SRC_DIR }}"),
            ):
                wf_a_expr = wf_a_clean.replace("env:\n", f"env:\n  {expr_key}: {expr_val}\n", 1)
                wf_a.write_text(wf_a_expr, encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError, msg=expr_key) as expr_ctx:
                    upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertIn(expr_key, str(expr_ctx.exception))
                self.assertEqual(wf_a.read_text(encoding="utf-8"), wf_a_expr)
                with patch.dict(sys.modules, {"yaml": None}):
                    with self.assertRaises(upgrade.UpgradeError, msg=f"{expr_key}-noyaml"):
                        upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            wf_a.write_text(wf_a_clean, encoding="utf-8")

            # Additional workflow-local standalone settings (CODE_MOWER_STANDALONE_VENV,
            # CODE_MOWER_BOOTSTRAP_PYTHON, and explicitly empty CODE_MOWER_STANDALONE_PATH: "" /
            # bare YAML null / shell empty assignment) in managed workflows fail closed both with
            # PyYAML and under pure-stdlib fallback.
            for extra_key, extra_yaml in (
                ("CODE_MOWER_STANDALONE_VENV", '"/opt/custom-venv"'),
                ("CODE_MOWER_BOOTSTRAP_PYTHON", '"/opt/py312/bin/python3"'),
                ("CODE_MOWER_STANDALONE_PATH", '""'),
                ("CODE_MOWER_STANDALONE_PATH", ""),
            ):
                env_line = f"  {extra_key}: {extra_yaml}" if extra_yaml else f"  {extra_key}:"
                wf_a_extra = wf_a_clean.replace("env:\n", f"env:\n{env_line}\n", 1)
                wf_a.write_text(wf_a_extra, encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError, msg=f"{extra_key}:{extra_yaml!r}") as ex_sa_ctx:
                    upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertIn(extra_key, str(ex_sa_ctx.exception))
                with patch.dict(sys.modules, {"yaml": None}):
                    with self.assertRaises(upgrade.UpgradeError, msg=f"{extra_key}:{extra_yaml!r}-noyaml"):
                        upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            for empty_shell in ('export CODE_MOWER_STANDALONE_PATH=""', "export CODE_MOWER_STANDALONE_PATH="):
                wf_a.write_text(
                    wf_a_clean.replace("        run: |\n", f"        run: |\n          {empty_shell}\n", 1),
                    encoding="utf-8",
                )
                with self.assertRaises(upgrade.UpgradeError, msg=empty_shell) as ex_sh_ctx:
                    upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertIn("CODE_MOWER_STANDALONE_PATH", str(ex_sh_ctx.exception))
            wf_a.write_text(wf_a_clean, encoding="utf-8")

            # A shell `CODE_MOWER_STANDALONE_REF="<sha>"` inside a managed workflow migrates
            # cleanly into tools/code_mower_standalone_pin.env when the pin file is missing.
            pin_file.unlink()
            shell_sha = "deadbeef0123456789abcdef0123456789abcdef"
            wf_a_mig = wf_a_clean.replace("        run: |\n", f'        run: |\n          CODE_MOWER_STANDALONE_REF="{shell_sha}"\n', 1)
            wf_a.write_text(wf_a_mig, encoding="utf-8")
            mig_r, mig_c = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual((mig_c, mig_r["pin_ref"]), (0, shell_sha))
            self.assertIn(f'CODE_MOWER_STANDALONE_REF="{shell_sha}"', pin_file.read_text(encoding="utf-8"))
            mig_chk, mig_chk_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((mig_chk_c, mig_chk["summary"]["updated"]), (0, 0))

            # Explicit --pin supersedes a managed workflow's shell `CODE_MOWER_STANDALONE_REF="v1.7.0"`
            # cleanly and leaves zero drift on the next --check.
            pin_file.unlink()
            wf_a_old_sh = wf_a_clean.replace("        run: |\n", '        run: |\n          CODE_MOWER_STANDALONE_REF="v1.7.0"\n', 1)
            wf_a.write_text(wf_a_old_sh, encoding="utf-8")
            sup_pin_r, sup_pin_c = upgrade.run_upgrade(repo=repo, profile="recommended", pin="v1.8.0", no_actionlint=True)
            self.assertEqual((sup_pin_c, sup_pin_r["pin_ref"]), (0, "v1.8.0"))
            self.assertIn('CODE_MOWER_STANDALONE_REF="v1.8.0"', pin_file.read_text(encoding="utf-8"))
            sup_pin_chk, sup_pin_chk_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((sup_pin_chk_c, sup_pin_chk["summary"]["updated"]), (0, 0))

            # Explicit --pin reconciles a managed workflow vs existing pin-file ref conflict
            # (pin file has v1.6.0, managed workflow has v1.7.0 -> --pin v1.8.0 succeeds + clean --check).
            pin_file.write_text('CODE_MOWER_STANDALONE_REF="v1.6.0"\n', encoding="utf-8")
            wf_a.write_text(wf_a_clean.replace("env:\n", 'env:\n  CODE_MOWER_STANDALONE_REF: "v1.7.0"\n', 1), encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError):
                upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            rec_pin_r, rec_pin_c = upgrade.run_upgrade(repo=repo, profile="recommended", pin="v1.8.0", no_actionlint=True)
            self.assertEqual((rec_pin_c, rec_pin_r["pin_ref"]), (0, "v1.8.0"))
            self.assertIn('CODE_MOWER_STANDALONE_REF="v1.8.0"', pin_file.read_text(encoding="utf-8"))
            rec_pin_chk, rec_pin_chk_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((rec_pin_chk_c, rec_pin_chk["summary"]["updated"]), (0, 0))

            # Unquoted numeric & leading-zero YAML scalars (`CODE_MOWER_STANDALONE_REF: 12345`
            # and `012345`) are preserved verbatim as `"12345"` / `"012345"` (never octal-coerced
            # to `"5349"`) via yaml.BaseLoader.
            for numeric_ref in ("12345", "012345"):
                pin_file.unlink()
                wf_a.write_text(
                    wf_a_clean.replace("env:\n", f"env:\n  CODE_MOWER_STANDALONE_REF: {numeric_ref}\n", 1),
                    encoding="utf-8",
                )
                num_r, num_c = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertEqual((num_c, num_r["pin_ref"]), (0, numeric_ref))
                self.assertIn(f'CODE_MOWER_STANDALONE_REF="{numeric_ref}"', pin_file.read_text(encoding="utf-8"))
                num_chk, num_chk_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
                self.assertEqual((num_chk_c, num_chk["summary"]["updated"]), (0, 0))

            # Flow-style inline YAML `env: {CODE_MOWER_STANDALONE_REF: v1.7.0}` (and quoted keys)
            # are recovered cleanly under pure-stdlib fallback (`sys.modules['yaml'] = None`),
            # while multiline/malformed flow env mappings fail closed instead of dropping pins.
            pin_file.unlink()
            wf_a.write_text(
                wf_a_clean.replace(
                    "    runs-on: ubuntu-latest\n",
                    '    runs-on: ubuntu-latest\n    env: {CODE_MOWER_STANDALONE_REF: v1.7.0, "CODE_MOWER_STANDALONE_REPO_URL": "https://github.com/acme/code-mower.git"}\n',
                    1,
                ),
                encoding="utf-8",
            )
            with patch.dict(sys.modules, {"yaml": None}):
                flow_r, flow_c = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual((flow_c, flow_r["pin_ref"]), (0, "v1.7.0"))
            self.assertIn('CODE_MOWER_STANDALONE_REF="v1.7.0"', pin_file.read_text(encoding="utf-8"))
            self.assertIn('CODE_MOWER_STANDALONE_REPO_URL="https://github.com/acme/code-mower.git"', pin_file.read_text(encoding="utf-8"))
            pin_file.unlink()
            wf_a.write_text(
                wf_a_clean.replace("    runs-on: ubuntu-latest\n", "    runs-on: ubuntu-latest\n    env: {\n      CODE_MOWER_STANDALONE_REF: v1.7.0\n    }\n", 1),
                encoding="utf-8",
            )
            with patch.dict(sys.modules, {"yaml": None}):
                with self.assertRaises(upgrade.UpgradeError) as bad_flow_ctx:
                    upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn("flow YAML env mapping", str(bad_flow_ctx.exception))
            wf_a.write_text(wf_a_clean, encoding="utf-8")

            # Shell-level standalone assignments inside `run:` blocks (e.g. export
            # CODE_MOWER_STANDALONE_REPO_URL=..., CODE_MOWER_STANDALONE_SOURCE_DIR=...,
            # CODE_MOWER_STANDALONE_VENV=...) in managed workflows fail closed.
            for shell_line, shell_key in (
                ('          export CODE_MOWER_STANDALONE_REPO_URL="https://github.com/custom/code-mower.git"\n', "CODE_MOWER_STANDALONE_REPO_URL"),
                ('          CODE_MOWER_STANDALONE_SOURCE_DIR="/opt/shell-src"\n', "CODE_MOWER_STANDALONE_SOURCE_DIR"),
                ('          env CODE_MOWER_STANDALONE_VENV="/opt/shell-venv" echo ok\n', "CODE_MOWER_STANDALONE_VENV"),
            ):
                wf_a_shell = wf_a_clean.replace("        run: |\n", f"        run: |\n{shell_line}", 1)
                self.assertNotEqual(wf_a_shell, wf_a_clean)
                wf_a.write_text(wf_a_shell, encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError, msg=shell_key) as sh_sa_ctx:
                    upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertIn(shell_key, str(sh_sa_ctx.exception))
            wf_a.write_text(wf_a_clean, encoding="utf-8")

            # Shell `export KEY=value` syntax and non-STANDALONE_* settings (e.g.
            # CODE_MOWER_BOOTSTRAP_PYTHON) in tools/code_mower_standalone_pin.env emit plain
            # `KEY="value"` assignments PLUS separate `export KEY` lines; arbitrary shell statements
            # (like `source ./other.env`) fail closed.
            pin_file.write_text(
                'export CODE_MOWER_STANDALONE_REPO_URL="ssh://git@github.com/example/code-mower.git"\n'
                'export CODE_MOWER_STANDALONE_REF="v1.7.5"\n'
                'export CODE_MOWER_STANDALONE_SOURCE_DIR="/opt/export-src"\n'
                'export CODE_MOWER_STANDALONE_VENV="/opt/custom-venv"\n'
                'export CODE_MOWER_STANDALONE_PATH=""\n'
                'export CODE_MOWER_BOOTSTRAP_PYTHON="/opt/py312/bin/python3"\n'
                'CUSTOM_PIN_NOTE="TODO"\n'
                'CUSTOM_PIN_STAGE="TBD"\n'
                'CODE_MOWER_STANDALONE_CHECKOUT_LOCK_STALE_SECONDS="60"\n',
                encoding="utf-8",
            )
            exp_r, exp_c = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual((exp_c, exp_r["pin_ref"]), (0, "v1.7.5"))
            self.assertIn("standalone_pin", exp_r["preserved_customizations"])
            exp_pin_text = pin_file.read_text(encoding="utf-8")
            self.assertIn('\nCODE_MOWER_STANDALONE_REPO_URL="ssh://git@github.com/example/code-mower.git"\n', exp_pin_text)
            self.assertIn('\nCODE_MOWER_STANDALONE_REF="v1.7.5"\n', exp_pin_text)
            self.assertEqual(upgrade.cm_migration._parse_standalone_pin_ref(exp_pin_text), "v1.7.5")
            self.assertIn('\nCODE_MOWER_STANDALONE_SOURCE_DIR="/opt/export-src"\n', exp_pin_text)
            self.assertIn('\nCODE_MOWER_STANDALONE_VENV="/opt/custom-venv"\n', exp_pin_text)
            self.assertIn('\nCODE_MOWER_STANDALONE_PATH=""\n', exp_pin_text)
            self.assertIn('\nCODE_MOWER_BOOTSTRAP_PYTHON="/opt/py312/bin/python3"\n', exp_pin_text)
            self.assertIn('\nCUSTOM_PIN_NOTE="TODO"\n', exp_pin_text)
            self.assertIn('\nCUSTOM_PIN_STAGE="TBD"\n', exp_pin_text)
            self.assertIn("\nexport CODE_MOWER_BOOTSTRAP_PYTHON\n", exp_pin_text)
            self.assertIn("\nexport CODE_MOWER_STANDALONE_PATH\n", exp_pin_text)
            self.assertIn("\nexport CODE_MOWER_STANDALONE_VENV\n", exp_pin_text)
            self.assertIn("\nexport CODE_MOWER_STANDALONE_REF\n", exp_pin_text)
            self.assertNotIn("export CODE_MOWER_STANDALONE_CHECKOUT_LOCK_STALE_SECONDS", exp_pin_text)
            exp_chk, exp_chk_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((exp_chk_c, exp_chk["summary"]["updated"]), (0, 0))
            for bad_stmt in (
                'CODE_MOWER_STANDALONE_REF="v1.7.5"\nsource ./other.env\n',
                'CODE_MOWER_STANDALONE_REF="v1.7.5"\nif [ -n "$FOO" ]; then echo hi; fi\n',
            ):
                pin_file.write_text(bad_stmt, encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError, msg=bad_stmt) as stmt_ctx:
                    upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertIn("unsupported shell", str(stmt_ctx.exception))
            for bad_compound in (
                'CODE_MOWER_STANDALONE_REF="v1.7.5"\nCODE_MOWER_STANDALONE_VENV=/opt/venv CODE_MOWER_BOOTSTRAP_PYTHON=/opt/python\n',
                'CODE_MOWER_STANDALONE_REF="v1.7.0" OTHER=1\n',
                'CODE_MOWER_STANDALONE_REF="v1.7.5"\nFOO="a" BAR="b"\n',
                'CODE_MOWER_STANDALONE_REF="v1.7.5"\nFOO=a; BAR=b\n',
                'CODE_MOWER_STANDALONE_REF="v1.7.5"\nexport A=1 B=2\n',
            ):
                pin_file.write_text(bad_compound, encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError, msg=bad_compound):
                    upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertEqual(pin_file.read_text(encoding="utf-8"), bad_compound)
            pin_file.write_text(
                'export CODE_MOWER_STANDALONE_REF="v1.7.5"\nCODE_MOWER_STANDALONE_REF="v1.8.0"\n',
                encoding="utf-8",
            )
            with self.assertRaises(upgrade.UpgradeError):
                upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)

            # Conflicting pin settings across two jobs within a SINGLE workflow fail closed
            # (both with PyYAML and under pure-stdlib fallback).
            pin_file.unlink()
            intra_wf = repo / ".github/workflows/standalone-intra-conflict.yml"
            intra_wf.write_text(
                "name: Intra Conflict\n"
                "on: workflow_dispatch\n"
                "jobs:\n"
                "  first:\n"
                "    runs-on: ubuntu-latest\n"
                "    env:\n"
                '      CODE_MOWER_STANDALONE_REF: "v1.9.0"\n'
                "    steps:\n"
                "      - run: echo first\n"
                "  second:\n"
                "    runs-on: ubuntu-latest\n"
                "    env:\n"
                '      CODE_MOWER_STANDALONE_REF: "v2.0.0"\n'
                "    steps:\n"
                "      - run: echo second\n",
                encoding="utf-8",
            )
            with self.assertRaises(upgrade.UpgradeError) as intra_ref_ctx:
                upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertIn("CODE_MOWER_STANDALONE_REF", str(intra_ref_ctx.exception))
            with patch.dict(sys.modules, {"yaml": None}):
                with self.assertRaises(upgrade.UpgradeError) as intra_noyaml_ctx:
                    upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertIn("CODE_MOWER_STANDALONE_REF", str(intra_noyaml_ctx.exception))

            intra_wf.write_text(
                "name: Intra URL Conflict\n"
                "on: workflow_dispatch\n"
                "jobs:\n"
                "  first:\n"
                "    runs-on: ubuntu-latest\n"
                "    env:\n"
                '      CODE_MOWER_STANDALONE_REPO_URL: "https://github.com/org-a/code-mower.git"\n'
                "    steps:\n"
                "      - run: echo first\n"
                "  second:\n"
                "    runs-on: ubuntu-latest\n"
                "    env:\n"
                '      CODE_MOWER_STANDALONE_REPO_URL: "https://github.com/org-b/code-mower.git"\n'
                "    steps:\n"
                "      - run: echo second\n",
                encoding="utf-8",
            )
            with self.assertRaises(upgrade.UpgradeError) as intra_url_ctx:
                upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertIn("CODE_MOWER_STANDALONE_REPO_URL", str(intra_url_ctx.exception))

            intra_wf.write_text(
                "name: Intra Source Dir Conflict\n"
                "on: workflow_dispatch\n"
                "jobs:\n"
                "  first:\n"
                "    runs-on: ubuntu-latest\n"
                "    env:\n"
                '      CODE_MOWER_STANDALONE_SOURCE_DIR: "/opt/src-a"\n'
                "    steps:\n"
                "      - run: echo first\n"
                "  second:\n"
                "    runs-on: ubuntu-latest\n"
                "    env:\n"
                '      CODE_MOWER_STANDALONE_SOURCE_DIR: "/opt/src-b"\n'
                "    steps:\n"
                "      - run: echo second\n",
                encoding="utf-8",
            )
            with self.assertRaises(upgrade.UpgradeError) as intra_src_ctx:
                upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertIn("CODE_MOWER_STANDALONE_SOURCE_DIR", str(intra_src_ctx.exception))

    def test_workflow_permissions_preserved_and_unmatched_or_malformed_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            notify = repo / ".github/workflows/needs-owner-notify.yml"
            orig = notify.read_text(encoding="utf-8")
            customized = orig.replace(
                "permissions:\n  issues: write\n  pull-requests: write\n",
                "permissions:\n  contents: read\n  issues: write\n  pull-requests: write\n",
                1,
            ).replace(
                "  notify:\n    runs-on: ubuntu-latest\n",
                "  notify:\n    runs-on: ubuntu-latest\n    permissions:\n      issues: write\n      pull-requests: read\n",
                1,
            ) + "\n# drifted-comment\n"
            notify.write_text(customized, encoding="utf-8")

            r1, c1 = upgrade.run_upgrade(repo=repo, profile="recommended")
            self.assertEqual(c1, 0)
            self.assertIn("workflow_permissions", r1["preserved_customizations"])
            updated = notify.read_text(encoding="utf-8")
            self.assertNotIn("# drifted-comment", updated)
            parsed = yaml.safe_load(updated)
            self.assertEqual(parsed["permissions"], {"contents": "read", "issues": "write", "pull-requests": "write"})
            self.assertEqual(parsed["jobs"]["notify"]["permissions"], {"issues": "write", "pull-requests": "read"})

            r2, c2 = upgrade.run_upgrade(repo=repo, profile="recommended", check=True)
            self.assertEqual((c2, r2["summary"]["updated"], r2["summary"]["created"]), (0, 0, 0))

        gen_wf = (
            "name: Perms\n"
            "on: push\n"
            "permissions:\n"
            "  contents: read\n"
            "jobs:\n"
            "  one:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: echo one\n"
            "  two:\n"
            "    runs-on: ubuntu-latest\n"
            "    permissions:\n"
            "      contents: read\n"
            "    steps:\n"
            "      - run: echo two\n"
        )
        ex_wf = gen_wf.replace(
            "permissions:\n  contents: read\n",
            "permissions:\n  contents: read\n  checks: write\n",
            1,
        ).replace(
            "    permissions:\n      contents: read\n",
            "    permissions:\n      contents: write\n      statuses: write\n",
            1,
        )
        merged, ok = upgrade._preserve_workflow_permissions(ex_wf, gen_wf, ".github/workflows/perms.yml")
        self.assertTrue(ok)
        parsed = yaml.safe_load(merged)
        self.assertEqual(parsed["permissions"], {"contents": "read", "checks": "write"})
        self.assertNotIn("permissions", parsed["jobs"]["one"])
        self.assertEqual(parsed["jobs"]["two"]["permissions"], {"contents": "write", "statuses": "write"})
        merged_again, ok_again = upgrade._preserve_workflow_permissions(merged, gen_wf, ".github/workflows/perms.yml")
        self.assertTrue(ok_again)
        self.assertEqual(merged_again, merged)

        # Unmatched job with custom permissions fails closed.
        ex_unmatched = gen_wf + (
            "  legacy:\n"
            "    runs-on: ubuntu-latest\n"
            "    permissions:\n"
            "      contents: write\n"
            "    steps:\n"
            "      - run: echo legacy\n"
        )
        with self.assertRaises(upgrade.UpgradeError):
            upgrade._preserve_workflow_permissions(ex_unmatched, gen_wf, ".github/workflows/perms.yml")

        # Malformed permissions value fails closed.
        ex_malformed = gen_wf.replace("  contents: read\n", "  contents: admin\n", 1)
        with self.assertRaises(upgrade.UpgradeError):
            upgrade._preserve_workflow_permissions(ex_malformed, gen_wf, ".github/workflows/perms.yml")

        # Duplicate top-level permissions fails closed.
        ex_dup_top = "permissions:\n  contents: read\n" + gen_wf
        with self.assertRaises(upgrade.UpgradeError):
            upgrade._preserve_workflow_permissions(ex_dup_top, gen_wf, ".github/workflows/perms.yml")

        # Quoted YAML permissions keys ("permissions": / 'permissions':) are preserved verbatim.
        ex_quoted = gen_wf.replace(
            "permissions:\n  contents: read\n",
            '"permissions":\n  contents: read\n  checks: write\n',
            1,
        ).replace(
            "    permissions:\n      contents: read\n",
            "    'permissions':\n      contents: write\n",
            1,
        )
        merged_q, ok_q = upgrade._preserve_workflow_permissions(ex_quoted, gen_wf, ".github/workflows/perms.yml")
        self.assertTrue(ok_q)
        self.assertIn('"permissions":', merged_q)
        self.assertIn("    'permissions':", merged_q)
        parsed_q = yaml.safe_load(merged_q)
        self.assertEqual(parsed_q["permissions"], {"contents": "read", "checks": "write"})
        self.assertEqual(parsed_q["jobs"]["two"]["permissions"], {"contents": "write"})
        merged_q_again, ok_q_again = upgrade._preserve_workflow_permissions(merged_q, gen_wf, ".github/workflows/perms.yml")
        self.assertTrue(ok_q_again)
        self.assertEqual(merged_q_again, merged_q)

        # Quoted "jobs": key + quoted job ID preserve job-level permissions; unparseable flow jobs fail closed.
        ex_quoted_jobs = (
            "name: Perms\n"
            "on: push\n"
            "permissions:\n"
            "  contents: read\n"
            '"jobs":\n'
            '  "one":\n'
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: echo one\n"
            '  "two":\n'
            "    runs-on: ubuntu-latest\n"
            "    permissions:\n"
            "      contents: write\n"
            "      issues: write\n"
            "    steps:\n"
            "      - run: echo two\n"
        )
        merged_qj, ok_qj = upgrade._preserve_workflow_permissions(ex_quoted_jobs, gen_wf, ".github/workflows/perms.yml")
        self.assertTrue(ok_qj)
        parsed_qj = yaml.safe_load(merged_qj)
        self.assertEqual(parsed_qj["jobs"]["two"]["permissions"], {"contents": "write", "issues": "write"})
        ex_flow_jobs = "name: Flow\non: push\njobs: { two: { permissions: { contents: write }, runs-on: ubuntu-latest } }\n"
        with self.assertRaises(upgrade.UpgradeError):
            upgrade._preserve_workflow_permissions(ex_flow_jobs, gen_wf, ".github/workflows/perms.yml")

        # Less-indented comment between permissions entries must NOT truncate the permissions block.
        ex_comment_perm = (
            "name: Perms\n"
            "on: push\n"
            "permissions:\n"
            "  contents: read\n"
            "# less-indented top-level comment between entries\n"
            "  checks: write\n"
            "# trailing comment before jobs\n"
            "jobs:\n"
            "  one:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: echo one\n"
            "  two:\n"
            "    runs-on: ubuntu-latest\n"
            "    permissions:\n"
            "      contents: write\n"
            "# less-indented job comment between entries\n"
            "      statuses: write\n"
            "    steps:\n"
            "      - run: echo two\n"
        )
        merged_cp, ok_cp = upgrade._preserve_workflow_permissions(ex_comment_perm, gen_wf, ".github/workflows/perms.yml")
        self.assertTrue(ok_cp)
        parsed_cp = yaml.safe_load(merged_cp)
        self.assertEqual(parsed_cp["permissions"], {"contents": "read", "checks": "write"})
        self.assertEqual(parsed_cp["jobs"]["two"]["permissions"], {"contents": "write", "statuses": "write"})
        merged_cp_again, ok_cp_again = upgrade._preserve_workflow_permissions(merged_cp, gen_wf, ".github/workflows/perms.yml")
        self.assertTrue(ok_cp_again)
        self.assertEqual(merged_cp_again, merged_cp)

    def test_custom_builder_lane_autodetected_and_lane_docs_preserved_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _make_repo(root, "custom_builders", builders=("codex", "custom-bot"))
            codex_doc = repo / "docs/lanes/codex.md"
            custom_doc = repo / "docs/lanes/custom-bot.md"
            dispatch = repo / ".github/workflows/dispatch-lanes.yml"
            outside_doc = root / "outside.md"
            outside_doc.write_text("# outside\n", encoding="utf-8")
            os.symlink(outside_doc, repo / "docs/lanes/symlink-bot.md")

            custom_codex_text = codex_doc.read_text(encoding="utf-8") + "\n# local standing instructions\n"
            codex_doc.write_text(custom_codex_text, encoding="utf-8")

            # Auto-detects custom-bot from dispatch-lanes.yml + docs/lanes/*.md (ignoring symlink-bot)
            # and preserves customized docs/lanes/codex.md by default.
            r1, c1 = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual(c1, 0)
            self.assertEqual(r1["builders"], ["codex", "custom-bot"])
            by_path = {f["path"]: f["status"] for f in r1["files"]}
            self.assertEqual(by_path["docs/lanes/codex.md"], "preserved_custom")
            self.assertIn("docs/lanes/codex.md", r1["preserved_customizations"])
            self.assertEqual(codex_doc.read_text(encoding="utf-8"), custom_codex_text)
            self.assertIn("--replace-docs", upgrade.render_upgrade_text(r1))

            # --check reports clean (0) when only custom docs are preserved.
            chk_r, chk_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((chk_c, chk_r["summary"]["updated"]), (0, 0))

            # Arbitrary Markdown files under docs/lanes/ (e.g. troubleshooting.md) are NOT
            # inferred as enabled builder lanes when dispatch-lanes.yml is absent.
            arb_repo = _make_repo(root, "arbitrary_lane_doc")
            (arb_repo / "docs/lanes").mkdir(parents=True, exist_ok=True)
            (arb_repo / "docs/lanes/troubleshooting.md").write_text("# Troubleshooting\n", encoding="utf-8")
            arb_r, arb_c = upgrade.run_upgrade(repo=arb_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((arb_c, arb_r["builders"]), (0, []))
            (arb_repo / "docs/lanes/codex.md").write_text("# Codex lane\n", encoding="utf-8")
            arb_r2, arb_c2 = upgrade.run_upgrade(repo=arb_repo, profile="recommended", dry_run=True, no_actionlint=True)
            self.assertEqual((arb_c2, arb_r2["builders"]), (0, ["codex"]))
            self.assertNotIn("troubleshooting", arb_r2["builders"])

            # Removing dispatch-lanes.yml still detects custom-bot when corroborated by docs/lanes/README.md.
            dispatch.unlink()
            r_doc_only, c_doc_only = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual((c_doc_only, r_doc_only["builders"]), (0, ["codex", "custom-bot"]))
            self.assertTrue(dispatch.is_file())

            # Removing BOTH dispatch-lanes.yml AND docs/lanes/custom-bot.md still retains custom-bot
            # from docs/lanes/README.md's lane table and recreates both files.
            dispatch.unlink()
            custom_doc.unlink()
            r_readme_only, c_readme_only = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual((c_readme_only, r_readme_only["builders"]), (0, ["codex", "custom-bot"]))
            self.assertTrue(dispatch.is_file())
            self.assertTrue(custom_doc.is_file())

            # Removing docs/lanes/custom-bot.md still detects custom-bot from dispatch-lanes.yml.
            custom_doc.unlink()
            r_wf_only, c_wf_only = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual((c_wf_only, r_wf_only["builders"]), (0, ["codex", "custom-bot"]))
            self.assertTrue(custom_doc.is_file())

            # Explicit --replace-docs overwrites customized docs/lanes/codex.md.
            rep_r, rep_c = upgrade.run_upgrade(repo=repo, profile="recommended", replace_docs=True, no_actionlint=True)
            self.assertEqual((rep_c, rep_r["summary"]["updated"]), (0, 1))
            self.assertNotIn("# local standing instructions", codex_doc.read_text(encoding="utf-8"))

            # Strict precedence: dispatch-lanes.yml (codex only) is NOT unioned with stale docs/lanes/claude.md.
            prec_repo = _make_repo(root, "prec", builders=("codex",))
            (prec_repo / "docs/lanes/claude.md").write_text("# stale claude lane doc\n", encoding="utf-8")
            pr, pc = upgrade.run_upgrade(repo=prec_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((pc, pr["builders"]), (0, ["codex"]))

            # When dispatch-lanes.yml is missing and docs/lanes/README.md lists only codex while a
            # stale docs/lanes/claude.md exists, upgrade fails closed requiring --builders instead
            # of silently re-enabling claude.
            prec_dispatch = prec_repo / ".github/workflows/dispatch-lanes.yml"
            prec_dispatch_text = prec_dispatch.read_text(encoding="utf-8")
            prec_dispatch.unlink()
            with self.assertRaises(upgrade.UpgradeError) as stale_doc_ctx:
                upgrade.run_upgrade(repo=prec_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertIn("--builders", str(stale_doc_ctx.exception))
            self.assertIn("claude", str(stale_doc_ctx.exception))
            prec_dispatch.write_text(prec_dispatch_text, encoding="utf-8")

            # Upgrading a codex-only repo with custom prose in docs/lanes/README.md to codex,claude
            # splices the updated Markdown lane table while preserving custom prose above and below,
            # and _detect_builders cleanly recovers both builders even if dispatch-lanes.yml is removed.
            rm_repo = _make_repo(root, "readme_reconcile", builders=("codex",))
            rm_path = rm_repo / "docs/lanes/README.md"
            orig_rm = rm_path.read_text(encoding="utf-8")
            custom_rm = "<!-- custom-prose-top -->\n" + orig_rm + "\n<!-- custom-prose-bottom -->\n"
            rm_path.write_text(custom_rm, encoding="utf-8")
            rm_r, rm_c = upgrade.run_upgrade(
                repo=rm_repo, profile="recommended", builders="codex,claude", replace_wrappers=True, no_actionlint=True,
            )
            self.assertEqual((rm_c, rm_r["builders"]), (0, ["codex", "claude"]))
            rm_by_path = {f["path"]: f["status"] for f in rm_r["files"]}
            self.assertEqual(rm_by_path["docs/lanes/README.md"], "update")
            self.assertIn("docs/lanes/README.md", rm_r["preserved_customizations"])
            updated_rm = rm_path.read_text(encoding="utf-8")
            self.assertIn("<!-- custom-prose-top -->", updated_rm)
            self.assertIn("<!-- custom-prose-bottom -->", updated_rm)
            self.assertIn("`lanes/codex.md`", updated_rm)
            self.assertIn("`lanes/claude.md`", updated_rm)
            rm_chk, rm_chk_c = upgrade.run_upgrade(repo=rm_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((rm_chk_c, rm_chk["summary"]["updated"]), (0, 0))
            (rm_repo / ".github/workflows/dispatch-lanes.yml").unlink()
            rm_cfg = config.load_config(rm_repo / "code-mower.yml")
            self.assertEqual(
                upgrade._detect_builders(rm_repo.resolve(), rm_cfg, None, init),
                ("codex", "claude"),
            )
            # If the Markdown lane table cannot be located when builders change, fail closed instructing --replace-docs.
            rm_path.write_text("# Custom Build Loop\n\nNo Markdown lane table here.\n", encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as no_tbl_ctx:
                upgrade.run_upgrade(repo=rm_repo, profile="recommended", builders="codex,claude", no_actionlint=True)
            self.assertIn("--replace-docs", str(no_tbl_ctx.exception))
            rm_rep_r, rm_rep_c = upgrade.run_upgrade(
                repo=rm_repo, profile="recommended", builders="codex,claude", replace_docs=True, no_actionlint=True,
            )
            self.assertEqual((rm_rep_c, rm_rep_r["builders"]), (0, ["codex", "claude"]))

            # Customizing a row OR adding a custom column in docs/lanes/README.md preserves local
            # edits (`preserved_custom`) when changing `--builders` by default, and updates it when
            # `replace_docs=True`.
            for custom_tbl_label, custom_tbl_text in (
                (
                    "custom-row",
                    orig_rm.replace("Mac runner |", "Mac runner (primary) |", 1),
                ),
                (
                    "custom-col",
                    orig_rm.replace(
                        "| Trigger |\n| --- | --- | --- | --- | --- |\n",
                        "| Trigger | Notes |\n| --- | --- | --- | --- | --- | --- |\n",
                        1,
                    ).replace("Mac runner |\n", "Mac runner | team-a |\n", 1),
                ),
            ):
                self.assertNotEqual(custom_tbl_text, orig_rm, msg=custom_tbl_label)
                rm_path.write_text(custom_tbl_text, encoding="utf-8")
                ct_r, ct_c = upgrade.run_upgrade(
                    repo=rm_repo, profile="recommended", builders="codex,claude", replace_wrappers=True, no_actionlint=True,
                )
                self.assertEqual(ct_c, 0, msg=custom_tbl_label)
                ct_by_path = {f["path"]: f["status"] for f in ct_r["files"]}
                self.assertEqual(ct_by_path["docs/lanes/README.md"], "preserved_custom", msg=custom_tbl_label)
                self.assertEqual(rm_path.read_text(encoding="utf-8"), custom_tbl_text, msg=custom_tbl_label)
            ct_rep_r, ct_rep_c = upgrade.run_upgrade(
                repo=rm_repo, profile="recommended", builders="codex,claude", replace_docs=True, no_actionlint=True,
            )
            self.assertEqual((ct_rep_c, next(f["status"] for f in ct_rep_r["files"] if f["path"] == "docs/lanes/README.md")), (0, "update"))
            self.assertNotIn("team-a", rm_path.read_text(encoding="utf-8"))
            self.assertIn("`lanes/claude.md`", rm_path.read_text(encoding="utf-8"))

            # Removing an unmodified builder row still reconciles cleanly, whereas customizing
            # a removed builder lane's display name or builder label preserves docs/lanes/README.md
            # (`preserved_custom`) by default and updates it when `replace_docs=True`.
            two_rm_text = rm_path.read_text(encoding="utf-8")
            rm_path.write_text("<!-- custom-prose-remove -->\n" + two_rm_text, encoding="utf-8")
            unmod_rem_r, unmod_rem_c = upgrade.run_upgrade(
                repo=rm_repo, profile="recommended", builders="codex", replace_wrappers=True, no_actionlint=True,
            )
            self.assertEqual(
                (unmod_rem_c, next(f["status"] for f in unmod_rem_r["files"] if f["path"] == "docs/lanes/README.md")),
                (0, "update"),
            )
            self.assertIn("<!-- custom-prose-remove -->", rm_path.read_text(encoding="utf-8"))
            self.assertNotIn("claude", rm_path.read_text(encoding="utf-8").lower())

            for rm_cust_label, rm_cust_text in (
                ("removed-display-name", two_rm_text.replace("| Claude |", "| Claude Custom |", 1)),
                ("removed-builder-label", two_rm_text.replace("`builder:claude`", "`builder:claude-team`", 1)),
            ):
                self.assertNotEqual(rm_cust_text, two_rm_text, msg=rm_cust_label)
                rm_path.write_text(rm_cust_text, encoding="utf-8")
                rem_r, rem_c = upgrade.run_upgrade(
                    repo=rm_repo, profile="recommended", builders="codex", replace_wrappers=True, no_actionlint=True,
                )
                self.assertEqual(rem_c, 0, msg=rm_cust_label)
                rem_by_path = {f["path"]: f["status"] for f in rem_r["files"]}
                self.assertEqual(rem_by_path["docs/lanes/README.md"], "preserved_custom", msg=rm_cust_label)
                self.assertEqual(rm_path.read_text(encoding="utf-8"), rm_cust_text, msg=rm_cust_label)
            rem_rep_r, rem_rep_c = upgrade.run_upgrade(
                repo=rm_repo, profile="recommended", builders="codex", replace_wrappers=True, replace_docs=True, no_actionlint=True,
            )
            self.assertEqual((rem_rep_c, next(f["status"] for f in rem_rep_r["files"] if f["path"] == "docs/lanes/README.md")), (0, "update"))
            self.assertNotIn("claude", rm_path.read_text(encoding="utf-8").lower())

            # Customized tools/lanes/run_mac_lane.sh inconsistent with newly added --builders fails closed.
            mac_sh = prec_repo / "tools/lanes/run_mac_lane.sh"
            mac_sh.write_text(mac_sh.read_text(encoding="utf-8") + "\n# local mac runner tweak\n", encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as mac_ctx:
                upgrade.run_upgrade(repo=prec_repo, profile="recommended", builders="codex,claude", no_actionlint=True)
            self.assertIn("claude", str(mac_ctx.exception))
            self.assertIn("--replace-wrappers", str(mac_ctx.exception))
            mac_ok_r, mac_ok_c = upgrade.run_upgrade(
                repo=prec_repo, profile="recommended", builders="codex,claude", replace_wrappers=True, no_actionlint=True,
            )
            self.assertEqual((mac_ok_c, mac_ok_r["builders"]), (0, ["codex", "claude"]))
            self.assertIn("codex|claude", mac_sh.read_text(encoding="utf-8"))

            # Customized tools/lanes/run_mac_lane.sh also fails closed when code-mower.yml policy
            # (e.g. trusted_authors / ready_label) drifts from the embedded script constants.
            mac_sh.write_text(mac_sh.read_text(encoding="utf-8") + "\n# local mac runner hook\n", encoding="utf-8")
            prec_cfg_path = prec_repo / "code-mower.yml"
            prec_cfg = config.load_config(prec_cfg_path)
            prec_cfg.setdefault("owner_surface", {})["ready_label"] = "queue:ready-v2"
            prec_cfg_path.write_text(_render_provider_catalog(prec_cfg), encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as pol_ctx:
                upgrade.run_upgrade(repo=prec_repo, profile="recommended", builders="codex,claude", no_actionlint=True)
            self.assertIn("ready_label", str(pol_ctx.exception))
            self.assertIn("--replace-wrappers", str(pol_ctx.exception))
            pol_ok_r, pol_ok_c = upgrade.run_upgrade(
                repo=prec_repo, profile="recommended", builders="codex,claude", replace_wrappers=True, no_actionlint=True,
            )
            self.assertEqual(pol_ok_c, 0)
            self.assertIn("queue:ready-v2", mac_sh.read_text(encoding="utf-8"))

            # upgrade works cleanly even when PyYAML (`yaml`) is unavailable in sys.modules.
            with patch.dict(sys.modules, {"yaml": None}):
                noyaml_r, noyaml_c = upgrade.run_upgrade(repo=prec_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertEqual((noyaml_c, noyaml_r["builders"]), (0, ["codex", "claude"]))
                perm_wf = "name: P\non: push\npermissions:\n  contents: read\njobs:\n  one:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n"
                perm_ex = perm_wf.replace("  contents: read\n", "  contents: write\n  checks: write\n", 1)
                perm_merged, perm_ok = upgrade._preserve_workflow_permissions(perm_ex, perm_wf, ".github/workflows/p.yml")
                self.assertTrue(perm_ok)
                self.assertIn("checks: write", perm_merged)

            # Ambiguous builder infrastructure (e.g. lane-mac-runner.yml / run_mac_lane.sh without
            # dispatch metadata or lane docs) fails closed requiring explicit --builders.
            ambig_b = _make_repo(root, "ambig_builders")
            (ambig_b / ".github/workflows/lane-mac-runner.yml").write_text(
                "name: Mac Runner\non: workflow_dispatch\njobs:\n  run:\n    runs-on: [self-hosted, macOS, code-mower-lane]\n    steps:\n      - uses: actions/checkout@v4\n",
                encoding="utf-8",
            )
            (ambig_b / "tools/lanes").mkdir(parents=True, exist_ok=True)
            (ambig_b / "tools/lanes/run_mac_lane.sh").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as ambig_ctx:
                upgrade.run_upgrade(repo=ambig_b, profile="recommended", check=True, no_actionlint=True)
            self.assertIn("--builders", str(ambig_ctx.exception))
            exp_r, exp_c = upgrade.run_upgrade(repo=ambig_b, profile="recommended", builders="codex", replace_wrappers=True, replace_workflows=True, no_actionlint=True)
            self.assertEqual((exp_c, exp_r["builders"]), (0, ["codex"]))

            # Malformed or invalid CODE_MOWER_BUILDER_LANES_JSON in dispatch-lanes.yml fails closed
            # requiring explicit --builders instead of returning partial/empty builders.
            bad_disp = _make_repo(root, "bad_dispatch", builders=("codex",))
            disp_wf = bad_disp / ".github/workflows/dispatch-lanes.yml"
            disp_orig = disp_wf.read_text(encoding="utf-8")
            for bad_json in (
                '[{"lane": "../invalid"}]',
                '[{"not_lane": "codex"}]',
                'not-valid-json',
            ):
                disp_wf.write_text(
                    re.sub(r"(CODE_MOWER_BUILDER_LANES_JSON:\s*).*", lambda m, j=bad_json: f"{m.group(1)}'{j}'", disp_orig),
                    encoding="utf-8",
                )
                with self.assertRaises(upgrade.UpgradeError, msg=bad_json) as bad_b_ctx:
                    upgrade.run_upgrade(repo=bad_disp, profile="recommended", check=True, no_actionlint=True)
                self.assertIn("--builders", str(bad_b_ctx.exception))

    def test_profile_resolution_builders_precedence_and_placeholder_rejection(self) -> None:
        base_cfg = config.load_config(EXAMPLE_CONFIG)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Ambiguous multi-profile config (recommended & public_oss share identical lanes) fails closed.
            ambig_repo = _make_repo(root, "ambig")
            with self.assertRaises(upgrade.UpgradeError):
                upgrade.run_upgrade(repo=ambig_repo, check=True, no_actionlint=True)

            # Single-profile config auto-selects without --profile.
            single_cfg = copy.deepcopy(base_cfg)
            single_cfg["profiles"] = {"only_prof": single_cfg["profiles"]["recommended"]}
            single_repo = _make_repo(root, "single", profile_id="only_prof", cfg_override=single_cfg)
            sr, sc = upgrade.run_upgrade(repo=single_repo, check=True, no_actionlint=True)
            self.assertEqual((sc, sr["profile"]), (0, "only_prof"))

            # Multi-profile config with distinct gate lane IDs auto-detects active profile & honors lane_runner_builders.
            dist_cfg = copy.deepcopy(base_cfg)
            dist_cfg["profiles"] = {
                "recommended": dist_cfg["profiles"]["recommended"],
                "codex_only": {"description": "Codex only", "lanes": ["codex"]},
            }
            dist_cfg.setdefault("owner_surface", {})["lane_runner_builders"] = ["claude"]
            dist_repo = _make_repo(root, "dist", profile_id="codex_only", builders=("claude",), cfg_override=dist_cfg)
            (dist_repo / "docs/lanes/codex.md").write_text("# leftover\n", encoding="utf-8")
            dr, dc = upgrade.run_upgrade(repo=dist_repo, check=True, no_actionlint=True)
            self.assertEqual((dc, dr["profile"], dr["builders"]), (0, "codex_only", ["claude"]))
            # Conflicting --builders override against saved owner_surface.lane_runner_builders fails closed.
            with self.assertRaises(upgrade.UpgradeError) as conf_b_ctx:
                upgrade.run_upgrade(repo=dist_repo, builders="codex", check=True, no_actionlint=True)
            self.assertIn("owner_surface.lane_runner_builders", str(conf_b_ctx.exception))
            match_r, match_c = upgrade.run_upgrade(repo=dist_repo, builders="claude", check=True, no_actionlint=True)
            self.assertEqual((match_c, match_r["builders"]), (0, ["claude"]))

            # Placeholder materialization preserves existing non-workflow files without blocking upgrade,
            # fails closed when a non-workflow target is absent, and ALWAYS fails closed when a managed
            # GitHub workflow template is unavailable (even if the workflow already exists on disk).
            wrapper_file = single_repo / "tools/code_mower"
            orig_wrapper = wrapper_file.read_text(encoding="utf-8")
            gate = single_repo / ".github/workflows/code-mower-gate.yml"
            orig_gate = gate.read_text(encoding="utf-8")
            real_mat = init._materialize_generated_file

            def fake_mat_wrapper(entry: dict, path: str, dest: Path, *, source_root: Path) -> init.MaterializedGeneratedFile:
                if path == "tools/code_mower":
                    return init.MaterializedGeneratedFile(entry=entry, path=path, destination=dest, text="# placeholder\n", placeholder=True)
                return real_mat(entry, path, dest, source_root=source_root)

            def fake_mat_workflow(entry: dict, path: str, dest: Path, *, source_root: Path) -> init.MaterializedGeneratedFile:
                if path == ".github/workflows/code-mower-gate.yml":
                    return init.MaterializedGeneratedFile(entry=entry, path=path, destination=dest, text="# placeholder\n", placeholder=True)
                return real_mat(entry, path, dest, source_root=source_root)

            with patch.object(init, "_materialize_generated_file", side_effect=fake_mat_wrapper):
                pr_ex, pc_ex = upgrade.run_upgrade(repo=single_repo, no_actionlint=True)
            by_path_ex = {f["path"]: f["status"] for f in pr_ex["files"]}
            self.assertEqual((pc_ex, by_path_ex["tools/code_mower"]), (0, "preserved"))
            self.assertIn("tools/code_mower", pr_ex["preserved_customizations"])
            self.assertEqual(wrapper_file.read_text(encoding="utf-8"), orig_wrapper)

            wrapper_file.unlink()
            with patch.object(init, "_materialize_generated_file", side_effect=fake_mat_wrapper):
                with self.assertRaises(upgrade.UpgradeError):
                    upgrade.run_upgrade(repo=single_repo, no_actionlint=True)
            self.assertFalse(wrapper_file.exists())
            wrapper_file.write_text(orig_wrapper, encoding="utf-8")

            with patch.object(init, "_materialize_generated_file", side_effect=fake_mat_workflow):
                with self.assertRaises(upgrade.UpgradeError) as wf_ph_chk:
                    upgrade.run_upgrade(repo=single_repo, check=True, no_actionlint=True)
                self.assertIn("missing packaged workflow template", str(wf_ph_chk.exception))
                with self.assertRaises(upgrade.UpgradeError) as wf_ph_app:
                    upgrade.run_upgrade(repo=single_repo, no_actionlint=True)
                self.assertIn("missing packaged workflow template", str(wf_ph_app.exception))
            self.assertEqual(gate.read_text(encoding="utf-8"), orig_gate)

    def test_security_actionlint_and_cli_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.yml"
            outside.write_text("do-not-touch\n", encoding="utf-8")
            r1 = _make_repo(root, "r1")
            gate = r1 / ".github/workflows/code-mower-gate.yml"
            gate.unlink()
            os.symlink(outside, gate)
            with self.assertRaises(upgrade.UpgradeError):
                upgrade.run_upgrade(repo=r1, profile="recommended", no_actionlint=True)
            self.assertEqual(outside.read_text(encoding="utf-8"), "do-not-touch\n")

            r2 = _make_repo(root, "r2")
            out_dir = root / "outside-wf"
            out_dir.mkdir()
            shutil.rmtree(r2 / ".github/workflows")
            os.symlink(out_dir, r2 / ".github/workflows")
            with self.assertRaises(upgrade.UpgradeError):
                upgrade.run_upgrade(repo=r2, profile="recommended", no_actionlint=True)

            # Non-directory parent component (regular file occupying `.github/workflows`) fails during planning.
            r2_file = _make_repo(root, "r2_file")
            shutil.rmtree(r2_file / ".github/workflows")
            (r2_file / ".github/workflows").write_text("not a dir\n", encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as pdir_ctx:
                upgrade.run_upgrade(repo=r2_file, profile="recommended", dry_run=True, no_actionlint=True)
            self.assertIn("not a directory", str(pdir_ctx.exception))

            # Alternate `.yaml` extension for a managed `.yml` workflow fails closed instead of
            # creating a duplicate `.yml` workflow alongside it (including builder workflows
            # dispatch-lanes.yaml and lane-mac-runner.yaml).
            alt_yaml_repo = _make_repo(root, "alt_yaml_wf")
            alt_gate_yml = alt_yaml_repo / ".github/workflows/code-mower-gate.yml"
            alt_gate_yaml = alt_yaml_repo / ".github/workflows/code-mower-gate.yaml"
            alt_gate_yml.rename(alt_gate_yaml)
            with self.assertRaises(upgrade.UpgradeError) as alt_wf_ctx:
                upgrade.run_upgrade(repo=alt_yaml_repo, profile="recommended", no_actionlint=True)
            self.assertIn("code-mower-gate.yaml", str(alt_wf_ctx.exception))
            self.assertFalse(alt_gate_yml.exists())

            alt_disp_repo = _make_repo(root, "alt_dispatch_yaml", builders=("codex",))
            alt_disp_yml = alt_disp_repo / ".github/workflows/dispatch-lanes.yml"
            alt_disp_yaml = alt_disp_repo / ".github/workflows/dispatch-lanes.yaml"
            alt_disp_yml.rename(alt_disp_yaml)
            shutil.rmtree(alt_disp_repo / "docs/lanes")
            with self.assertRaises(upgrade.UpgradeError) as alt_disp_ctx:
                upgrade.run_upgrade(repo=alt_disp_repo, profile="recommended", no_actionlint=True)
            self.assertIn("dispatch-lanes.yaml", str(alt_disp_ctx.exception))
            self.assertFalse(alt_disp_yml.exists())

            alt_mac_repo = _make_repo(root, "alt_mac_yaml")
            (alt_mac_repo / ".github/workflows/lane-mac-runner.yaml").write_text(
                "name: Mac Runner\non: workflow_dispatch\njobs:\n  run:\n    runs-on: self-hosted\n    steps:\n      - run: echo ok\n",
                encoding="utf-8",
            )
            with self.assertRaises(upgrade.UpgradeError) as alt_mac_ctx:
                upgrade.run_upgrade(repo=alt_mac_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertIn("lane-mac-runner.yaml", str(alt_mac_ctx.exception))

            r3 = _make_repo(root, "r3")
            for bad_pin in (
                "../bad",
                "v1.0; rm -rf /",
                "<pin-a-reviewed-code-mower-commit-or-tag>",
                "v1.0\n",
                "a//b",
                "v1/",
                "v1.7.0.lock",
                "v1.7.0.",
                "foo/.bar",
                "foo/bar.lock",
            ):
                with self.assertRaises(upgrade.UpgradeError, msg=bad_pin):
                    upgrade.run_upgrade(repo=r3, profile="recommended", pin=bad_pin, no_actionlint=True)
            for empty_builders in ("", "   "):
                with self.assertRaises(upgrade.UpgradeError, msg=repr(empty_builders)):
                    upgrade.run_upgrade(repo=r3, profile="recommended", builders=empty_builders, no_actionlint=True)

            # Alternate --config paths outside or distinct from <repo_root>/code-mower.yml fail closed.
            alt_inside = r3 / "alt-code-mower.yml"
            shutil.copy2(r3 / "code-mower.yml", alt_inside)
            alt_outside = root / "outside-code-mower.yml"
            shutil.copy2(r3 / "code-mower.yml", alt_outside)
            for bad_cfg in ("alt-code-mower.yml", str(alt_outside)):
                with self.assertRaises(upgrade.UpgradeError, msg=bad_cfg):
                    upgrade.run_upgrade(repo=r3, config=bad_cfg, profile="recommended", check=True, no_actionlint=True)
            ok_cfg_r, ok_cfg_c = upgrade.run_upgrade(repo=r3, config=str(r3 / "code-mower.yml"), profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((ok_cfg_c, ok_cfg_r["status"]), (0, "ok"))

            with patch.object(workflow_actionlint, "run_actionlint_on_workflows", side_effect=workflow_actionlint.WorkflowLintUnavailable("missing")):
                ar, ac = upgrade.run_upgrade(repo=r3, profile="recommended", check=True)
            self.assertEqual((ac, ar["validation"]["actionlint"]), (0, "skipped_not_installed"))

            with patch.object(workflow_actionlint, "run_actionlint_on_workflows", side_effect=workflow_actionlint.WorkflowLintError("bad yaml")):
                with self.assertRaises(upgrade.UpgradeError) as ctx:
                    upgrade.run_upgrade(repo=r3, profile="recommended")
            self.assertEqual(ctx.exception.actionlint, "failed")

            help_buf, out, err = io.StringIO(), io.StringIO(), io.StringIO()
            with redirect_stdout(help_buf), self.assertRaises(SystemExit) as cm:
                cli.main(["upgrade", "--help"])
            self.assertEqual(cm.exception.code, 0)
            self.assertIn("--replace-wrappers", help_buf.getvalue())
            self.assertIn("--replace-docs", help_buf.getvalue())
            self.assertIn("--replace-workflows", help_buf.getvalue())
            with redirect_stdout(out):
                self.assertEqual(cli.main(["upgrade", "--repo", str(r3), "--profile", "recommended", "--check", "--json", "--no-actionlint"]), 0)
            self.assertEqual(json.loads(out.getvalue())["schema"], upgrade.UPGRADE_REPORT_SCHEMA)
            (r3 / "code-mower.yml").write_text("schema_version: invalid\n", encoding="utf-8")
            with redirect_stderr(err):
                self.assertEqual(cli.main(["upgrade", "--repo", str(r3), "--profile", "recommended"]), 2)
            self.assertIn("error:", err.getvalue())

    def test_refreshes_existing_setup_summaries_surfaces_overrides_and_reports_partial_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # (a) Existing generated setup summary files are checked for drift and refreshed on apply,
            # preserving repo-specific labels/secrets/vars, preserving customized smoke-tests.sh by
            # default (`preserved_custom` unless `--replace-wrappers`), and keeping replaced
            # smoke-tests.sh portable.
            repo = _make_repo(root, "summaries")
            summary_names = ("labels.txt", "required-secrets.txt", "required-variables.txt", "smoke-tests.sh")
            (repo / "labels.txt").write_text("# stale summary\nteam:platform\npriority:p0\nteam:platform\n", encoding="utf-8")
            (repo / "required-secrets.txt").write_text("# stale summary\nCUSTOM_REPO_SECRET\n", encoding="utf-8")
            (repo / "required-variables.txt").write_text("# stale summary\nCUSTOM_REPO_VAR\n", encoding="utf-8")
            custom_smoke = "#!/usr/bin/env bash\nset -euo pipefail\npytest tests/smoke_product.py\n"
            (repo / "smoke-tests.sh").write_text(custom_smoke, encoding="utf-8")
            os.chmod(repo / "smoke-tests.sh", 0o755)

            chk_r, chk_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            chk_by_path = {f["path"]: f["status"] for f in chk_r["files"]}
            self.assertEqual((chk_c, chk_r["summary"]["updated"]), (1, 3))
            for name in ("labels.txt", "required-secrets.txt", "required-variables.txt"):
                self.assertEqual(chk_by_path[name], "update")
            self.assertEqual(chk_by_path["smoke-tests.sh"], "preserved_custom")

            app_r, app_c = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual((app_c, app_r["summary"]["updated"]), (0, 3))
            self.assertIn("labels.txt", app_r["preserved_customizations"])
            self.assertIn("required-secrets.txt", app_r["preserved_customizations"])
            self.assertIn("required-variables.txt", app_r["preserved_customizations"])
            self.assertIn("smoke-tests.sh", app_r["preserved_customizations"])
            self.assertEqual((repo / "smoke-tests.sh").read_text(encoding="utf-8"), custom_smoke)
            labels_lines = (repo / "labels.txt").read_text(encoding="utf-8").splitlines()
            self.assertIn("builder:codex", labels_lines)
            self.assertEqual(labels_lines.count("team:platform"), 1)
            self.assertEqual(labels_lines[-2:], ["priority:p0", "team:platform"])
            sec_lines = (repo / "required-secrets.txt").read_text(encoding="utf-8").splitlines()
            self.assertIn("DISPATCH_TOKEN", sec_lines)
            self.assertIn("CUSTOM_REPO_SECRET", sec_lines)
            var_lines = (repo / "required-variables.txt").read_text(encoding="utf-8").splitlines()
            self.assertIn("CUSTOM_REPO_VAR", var_lines)
            self.assertNotIn("# stale summary", "\n".join(var_lines))

            # Non-executable customized smoke-tests.sh repairs mode while keeping content,
            # and `--replace-wrappers` replaces it with the portable generated script.
            os.chmod(repo / "smoke-tests.sh", 0o644)
            cm_r, cm_c = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            cm_by_path = {f["path"]: f["status"] for f in cm_r["files"]}
            self.assertEqual((cm_c, cm_by_path["smoke-tests.sh"]), (0, "chmod"))
            self.assertEqual((repo / "smoke-tests.sh").read_text(encoding="utf-8"), custom_smoke)
            self.assertNotEqual(stat.S_IMODE((repo / "smoke-tests.sh").stat().st_mode) & stat.S_IXUSR, 0)

            with patch.object(sys, "argv", ["/opt/custom-venv/bin/code-mower", "upgrade"]):
                rep_sm_r, rep_sm_c = upgrade.run_upgrade(
                    repo=repo, profile="recommended", replace_wrappers=True, no_actionlint=True,
                )
            self.assertEqual((rep_sm_c, rep_sm_r["summary"]["updated"]), (0, 1))
            smoke_text = (repo / "smoke-tests.sh").read_text(encoding="utf-8")
            self.assertTrue(smoke_text.startswith("#!/usr/bin/env bash\n"))
            self.assertIn("code-mower config validate code-mower.yml", smoke_text)
            self.assertNotIn("/opt/custom-venv/bin/code-mower", smoke_text)
            self.assertNotIn(str(repo), smoke_text)
            self.assertNotIn(str(repo.resolve()), smoke_text)
            self.assertNotEqual(stat.S_IMODE((repo / "smoke-tests.sh").stat().st_mode) & stat.S_IXUSR, 0)

            clean_r, clean_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            clean_by_path = {f["path"]: f["status"] for f in clean_r["files"]}
            self.assertEqual((clean_c, clean_r["summary"]["updated"], clean_r["summary"]["created"]), (0, 0, 0))
            for name in summary_names:
                self.assertEqual(clean_by_path[name], "unchanged")

            # (b) Preserved workflow permissions, token bindings, and custom App token steps sync
            # custom secrets/vars into required-secrets.txt & required-variables.txt and are surfaced
            # explicitly in both JSON and text output even when bytes are unchanged.
            notify = repo / ".github/workflows/needs-owner-notify.yml"
            notify.write_text(
                notify.read_text(encoding="utf-8")
                .replace("permissions:\n  issues: write\n  pull-requests: write\n", "permissions:\n  contents: read\n  issues: write\n  pull-requests: write\n", 1)
                .replace("GH_TOKEN: ${{ github.token }}", "GH_TOKEN: ${{ secrets.CUSTOM_NOTIFY_PAT }}", 1),
                encoding="utf-8",
            )
            gate = repo / ".github/workflows/code-mower-gate.yml"
            gate.write_text(
                gate.read_text(encoding="utf-8").replace(
                    "          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n",
                    "          app-id: ${{ secrets.CUSTOM_GATE_APP_ID }}\n          owner: ${{ vars.CUSTOM_GATE_OWNER_VAR }}\n",
                    1,
                ),
                encoding="utf-8",
            )
            sync_r, sync_c = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual((sync_c, sync_r["summary"]["updated"]), (0, 2))
            synced_secrets = (repo / "required-secrets.txt").read_text(encoding="utf-8").splitlines()
            synced_vars = (repo / "required-variables.txt").read_text(encoding="utf-8").splitlines()
            self.assertIn("CUSTOM_REPO_SECRET", synced_secrets)
            self.assertIn("CUSTOM_NOTIFY_PAT", synced_secrets)
            self.assertIn("CUSTOM_GATE_APP_ID", synced_secrets)
            self.assertIn("CUSTOM_REPO_VAR", synced_vars)
            self.assertIn("CUSTOM_GATE_OWNER_VAR", synced_vars)
            ov_r, ov_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((ov_c, ov_r["summary"]["updated"], ov_r["summary"]["created"]), (0, 0, 0))
            overrides = ov_r["preserved_overrides"]
            kinds = {(o["path"], o["kind"], o["field"]) for o in overrides}
            self.assertIn((".github/workflows/needs-owner-notify.yml", "workflow_permissions", "permissions"), kinds)
            self.assertIn((".github/workflows/needs-owner-notify.yml", "token_binding", "GH_TOKEN"), kinds)
            self.assertIn((".github/workflows/code-mower-gate.yml", "github_app_token_step", "step"), kinds)
            tok_ov = next(o for o in overrides if o["kind"] == "token_binding" and o["field"] == "GH_TOKEN")
            self.assertEqual(tok_ov["preserved"], "${{ secrets.CUSTOM_NOTIFY_PAT }}")
            self.assertEqual(tok_ov["displaced"], "${{ github.token }}")
            rendered_text = upgrade.render_upgrade_text(ov_r)
            self.assertIn("Preserved overrides (", rendered_text)
            self.assertIn("${{ secrets.CUSTOM_NOTIFY_PAT }}", rendered_text)
            self.assertIn("displaced template: ${{ github.token }}", rendered_text)
            self.assertIn("[top-level permissions]: kept", rendered_text)

            json_out = io.StringIO()
            with redirect_stdout(json_out):
                self.assertEqual(cli.main(["upgrade", "--repo", str(repo), "--profile", "recommended", "--check", "--json", "--no-actionlint"]), 0)
            cli_payload = json.loads(json_out.getvalue())
            self.assertEqual(cli_payload["preserved_overrides"], overrides)

            # Literal credential token values (non-expression) are redacted in JSON & text reports
            # while remaining preserved verbatim inside the workflow file (both job-level & step-level).
            lit_repo = _make_repo(root, "literal_redact", builders=("codex",))
            lit_secret = "literal_secret_value_not_an_expr_98765"
            lit_notify = lit_repo / ".github/workflows/needs-owner-notify.yml"
            lit_notify.write_text(
                lit_notify.read_text(encoding="utf-8").replace("GH_TOKEN: ${{ github.token }}", f"GH_TOKEN: {lit_secret}", 1) + "\n# drift\n",
                encoding="utf-8",
            )
            lit_disp = lit_repo / ".github/workflows/dispatch-lanes.yml"
            lit_disp.write_text(
                lit_disp.read_text(encoding="utf-8").replace("GH_TOKEN: ${{ secrets.DISPATCH_TOKEN || '' }}", f'GH_TOKEN: "{lit_secret}"', 1) + "\n# drift\n",
                encoding="utf-8",
            )
            lit_r, lit_c = upgrade.run_upgrade(repo=lit_repo, profile="recommended", no_actionlint=True)
            self.assertEqual(lit_c, 0)
            self.assertIn(lit_secret, lit_notify.read_text(encoding="utf-8"))
            self.assertIn(lit_secret, lit_disp.read_text(encoding="utf-8"))
            lit_json = json.dumps(lit_r)
            lit_text = upgrade.render_upgrade_text(lit_r)
            self.assertNotIn(lit_secret, lit_json)
            self.assertNotIn(lit_secret, lit_text)
            lit_ovs = [o for o in lit_r["preserved_overrides"] if o["kind"] == "token_binding"]
            self.assertEqual(len(lit_ovs), 2)
            self.assertTrue(all(o["preserved"] == "[REDACTED_LITERAL]" for o in lit_ovs))
            self.assertIn("[REDACTED_LITERAL]", lit_text)

            # WorkflowLintError diagnostics containing literal tokens or token prefixes are
            # redacted in both text and JSON error output.
            fake_prefixed = "ghp" + "_ExampleSyntheticTokenValue99999"
            lint_exc = workflow_actionlint.WorkflowLintError(
                f".github/workflows/needs-owner-notify.yml:35: error\n"
                f"          GH_TOKEN: {lit_secret}\n"
                f"          DISPATCH_TOKEN: {fake_prefixed}\n"
            )
            with patch.object(workflow_actionlint, "run_actionlint_on_workflows", side_effect=lint_exc):
                with self.assertRaises(upgrade.UpgradeError) as lint_red_ctx:
                    upgrade.run_upgrade(repo=lit_repo, profile="recommended", check=True)
            redacted_msg = str(lint_red_ctx.exception)
            self.assertNotIn(lit_secret, redacted_msg)
            self.assertNotIn(fake_prefixed, redacted_msg)
            self.assertIn("[REDACTED_LITERAL]", redacted_msg)
            lint_json_buf = io.StringIO()
            with patch.object(workflow_actionlint, "run_actionlint_on_workflows", side_effect=lint_exc), redirect_stdout(lint_json_buf):
                self.assertEqual(cli.main(["upgrade", "--repo", str(lit_repo), "--profile", "recommended", "--check", "--json"]), 2)
            self.assertNotIn(lit_secret, lint_json_buf.getvalue())
            self.assertNotIn(fake_prefixed, lint_json_buf.getvalue())
            self.assertIn("[REDACTED_LITERAL]", lint_json_buf.getvalue())

            # Malformed existing workflow YAML containing a literal credential must NOT leak
            # the raw source snippet or secret into UpgradeError or CLI JSON/stderr output.
            bad_yaml_wf = (
                "name: Broken\n"
                "on: push\n"
                "jobs:\n"
                "  run:\n"
                "    env:\n"
                f"      GH_TOKEN: {lit_secret} : [unclosed\n"
            )
            lit_notify.write_text(bad_yaml_wf, encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as bad_yaml_ctx:
                upgrade.run_upgrade(repo=lit_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertNotIn(lit_secret, str(bad_yaml_ctx.exception))
            self.assertIn("line", str(bad_yaml_ctx.exception))
            bad_yaml_json = io.StringIO()
            with redirect_stdout(bad_yaml_json):
                self.assertEqual(cli.main(["upgrade", "--repo", str(lit_repo), "--profile", "recommended", "--check", "--json", "--no-actionlint"]), 2)
            self.assertNotIn(lit_secret, bad_yaml_json.getvalue())

            # (c) Partial-apply failure names all already-updated paths in UpgradeError.
            part_repo = _make_repo(root, "partial")
            f1 = part_repo / ".github/workflows/code-mower-gate.yml"
            f2 = part_repo / ".github/workflows/needs-owner-notify.yml"
            f1.write_text(f1.read_text(encoding="utf-8") + "\n# drift-1\n", encoding="utf-8")
            f2.write_text(f2.read_text(encoding="utf-8") + "\n# drift-2\n", encoding="utf-8")
            real_write = upgrade._atomic_write
            call_count = 0

            def fail_on_second(r_root: Path, rel_path: str, text: str, mode: int) -> None:
                nonlocal call_count
                call_count += 1
                if call_count == 2:
                    raise OSError("simulated write failure")
                real_write(r_root, rel_path, text, mode)

            with patch.object(upgrade, "_atomic_write", side_effect=fail_on_second):
                with self.assertRaises(upgrade.UpgradeError) as part_ctx:
                    upgrade.run_upgrade(repo=part_repo, profile="recommended", no_actionlint=True)
            err_msg = str(part_ctx.exception)
            self.assertIn("partial apply", err_msg)
            self.assertIn(".github/workflows/code-mower-gate.yml", err_msg)
            self.assertIn("simulated write failure", err_msg)

            # (d) Quoted YAML token keys ("GH_TOKEN": / 'DISPATCH_TOKEN':) are preserved, while
            # flow-style mappings (env: { GH_TOKEN: ... }) and multi-line scalars fail closed
            # both with PyYAML and under pure-stdlib fallback.
            gen_tok_wf = (
                "name: TokFmt\n"
                "on: push\n"
                "jobs:\n"
                "  run:\n"
                "    runs-on: ubuntu-latest\n"
                "    env:\n"
                "      DISPATCH_TOKEN: ${{ secrets.DISPATCH_TOKEN }}\n"
                "    steps:\n"
                "      - name: Notify\n"
                "        env:\n"
                "          GH_TOKEN: ${{ github.token }}\n"
                "        run: echo ok\n"
            )
            ex_quoted_tok = (
                "name: TokFmt\n"
                "on: push\n"
                "jobs:\n"
                "  run:\n"
                "    runs-on: ubuntu-latest\n"
                "    env:\n"
                "      'DISPATCH_TOKEN': ${{ secrets.ORG_DISPATCH_PAT }}\n"
                "    steps:\n"
                "      - name: Notify\n"
                "        env:\n"
                '          "GH_TOKEN": ${{ secrets.ORG_NOTIFY_PAT }}\n'
                "        run: echo ok\n"
            )
            merged_qt, ok_qt = upgrade._preserve_github_app_token_step(ex_quoted_tok, gen_tok_wf, ".github/workflows/tok.yml")
            self.assertTrue(ok_qt)
            parsed_qt = yaml.safe_load(merged_qt)
            self.assertEqual(parsed_qt["jobs"]["run"]["env"]["DISPATCH_TOKEN"], "${{ secrets.ORG_DISPATCH_PAT }}")
            self.assertEqual(parsed_qt["jobs"]["run"]["steps"][0]["env"]["GH_TOKEN"], "${{ secrets.ORG_NOTIFY_PAT }}")
            with patch.dict(sys.modules, {"yaml": None}):
                merged_qt_ny, ok_qt_ny = upgrade._preserve_github_app_token_step(ex_quoted_tok, gen_tok_wf, ".github/workflows/tok.yml")
            self.assertEqual((ok_qt_ny, merged_qt_ny), (True, merged_qt))

            ex_flow_tok = (
                "name: TokFlow\n"
                "on: push\n"
                "jobs:\n"
                "  run:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - name: Notify\n"
                "        env: { GH_TOKEN: ${{ secrets.ORG_NOTIFY_PAT }} }\n"
                "        run: echo ok\n"
            )
            with self.assertRaises(upgrade.UpgradeError):
                upgrade._preserve_github_app_token_step(ex_flow_tok, gen_tok_wf, ".github/workflows/tok.yml")
            with patch.dict(sys.modules, {"yaml": None}):
                with self.assertRaises(upgrade.UpgradeError):
                    upgrade._preserve_github_app_token_step(ex_flow_tok, gen_tok_wf, ".github/workflows/tok.yml")

            ex_multiline_tok = (
                "name: TokMulti\n"
                "on: push\n"
                "jobs:\n"
                "  run:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - name: Notify\n"
                "        env:\n"
                "          GH_TOKEN: >-\n"
                "            ${{ secrets.ORG_NOTIFY_PAT }}\n"
                "        run: echo ok\n"
            )
            with self.assertRaises(upgrade.UpgradeError):
                upgrade._preserve_github_app_token_step(ex_multiline_tok, gen_tok_wf, ".github/workflows/tok.yml")

            # (e) _atomic_write cleans up temp files even when write/flush/fsync fails.
            tmp_repo = root / "atomic_cleanup"
            tmp_repo.mkdir()
            tmp_repo = tmp_repo.resolve()
            with patch.object(upgrade.os, "fsync", side_effect=OSError("fsync failed")):
                with self.assertRaises(OSError):
                    upgrade._atomic_write(tmp_repo, "sample.txt", "hello\n", 0o644)
            leftovers = list(tmp_repo.glob(".code-mower-upgrade-*.tmp"))
            self.assertEqual(leftovers, [])
            self.assertFalse((tmp_repo / "sample.txt").exists())

            # (f) Repository-specific support script paths in managed workflows (e.g. weekly-status.yml
            # invoking tools/custom_status_report.py or scripts/custom_helper.sh) fail closed instead
            # of being silently overwritten.
            sup_repo = _make_repo(root, "custom_support_paths")
            weekly = sup_repo / ".github/workflows/weekly-status.yml"
            weekly_custom = weekly.read_text(encoding="utf-8").replace(
                "tools/status_report.py",
                "tools/custom_status_report.py",
                1,
            )
            weekly.write_text(weekly_custom, encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as sup_ctx:
                upgrade.run_upgrade(repo=sup_repo, profile="recommended", no_actionlint=True)
            self.assertIn("tools/custom_status_report.py", str(sup_ctx.exception))
            self.assertEqual(weekly.read_text(encoding="utf-8"), weekly_custom)
            weekly_script = weekly_custom.replace("tools/custom_status_report.py", "./scripts/custom_helper.sh", 1)
            weekly.write_text(weekly_script, encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as sup_script_ctx:
                upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertIn("scripts/custom_helper.sh", str(sup_script_ctx.exception))
            for ext_path in (".github/scripts/custom_status.py", "./bin/custom_helper.sh", "./bin/custom_runner"):
                weekly.write_text(weekly_custom.replace("tools/custom_status_report.py", ext_path, 1), encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError, msg=ext_path) as sup_ext_ctx:
                    upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn(ext_path.removeprefix("./"), str(sup_ext_ctx.exception))
            for root_cmd, expected_tok in (
                ("bash custom-status.sh", "custom-status.sh"),
                ("python3 custom_report.py", "custom_report.py"),
                ('python3 "custom_report.py"', "custom_report.py"),
                ("bash 'custom-status.sh'", "custom-status.sh"),
                ('python3 ".github/scripts/custom_quoted.py"', ".github/scripts/custom_quoted.py"),
                ("bash -e custom-status.sh", "custom-status.sh"),
            ):
                weekly.write_text(weekly_custom.replace("python3 tools/custom_status_report.py", root_cmd, 1), encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError, msg=root_cmd) as sup_root_ctx:
                    upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn(expected_tok, str(sup_root_ctx.exception))

            # Custom `working-directory` overrides (step-level and defaults.run) fail closed
            # both with PyYAML and under pure-stdlib fallback.
            weekly_orig = (sup_repo / ".github/workflows/weekly-status.yml")
            weekly_base = _make_repo(root, "wd_base").joinpath(".github/workflows/weekly-status.yml").read_text(encoding="utf-8")
            weekly_step_wd = weekly_base.replace("        run: |\n", "        working-directory: subrepo\n        run: |\n", 1)
            weekly_orig.write_text(weekly_step_wd, encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as wd_step_ctx:
                upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertIn("working-directory", str(wd_step_ctx.exception))
            with patch.dict(sys.modules, {"yaml": None}):
                with self.assertRaises(upgrade.UpgradeError) as wd_ny_ctx:
                    upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn("working-directory", str(wd_ny_ctx.exception))
            weekly_top_wd = weekly_base.replace("jobs:\n", "defaults:\n  run:\n    working-directory: packages/app\njobs:\n", 1)
            weekly_orig.write_text(weekly_top_wd, encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as wd_top_ctx:
                upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertIn("working-directory", str(wd_top_ctx.exception))

            # Customized `runs-on` runner selections (scalar or list) fail closed both with
            # PyYAML and under pure-stdlib fallback instead of resetting to ubuntu-latest.
            for custom_runs_on in ("runs-on: self-hosted", "runs-on: [self-hosted, macOS]"):
                weekly_runner = weekly_base.replace("runs-on: ubuntu-latest", custom_runs_on, 1)
                weekly_orig.write_text(weekly_runner, encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError, msg=custom_runs_on) as ro_ctx:
                    upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn("runs-on", str(ro_ctx.exception))
                with patch.dict(sys.modules, {"yaml": None}):
                    with self.assertRaises(upgrade.UpgradeError, msg=f"{custom_runs_on}-noyaml") as ro_ny_ctx:
                        upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                    self.assertIn("runs-on", str(ro_ny_ctx.exception))

            # Workflow-specific data/reporting path env overrides (*_PATH, *_FILE, *_DIR, *_LOG, *_REPORT)
            # fail closed both with PyYAML and under pure-stdlib fallback instead of being overwritten.
            for env_edit_key, weekly_mod in (
                (
                    "REVIEWER_SPEND_PATH",
                    weekly_base.replace(
                        'REVIEWER_SPEND_PATH: ".code-mower/reviewer-spend.json"',
                        "REVIEWER_SPEND_PATH: reports/spend.json",
                        1,
                    ),
                ),
                (
                    "REVIEWER_SPEND_PATH",
                    weekly_base.replace(
                        'REVIEWER_SPEND_PATH: ".code-mower/reviewer-spend.json"',
                        'REVIEWER_SPEND_PATH: ""',
                        1,
                    ),
                ),
                (
                    "STATUS_REPORT_FILE",
                    weekly_base.replace(
                        'REVIEWER_SPEND_PATH: ".code-mower/reviewer-spend.json"\n',
                        'REVIEWER_SPEND_PATH: ".code-mower/reviewer-spend.json"\n  STATUS_REPORT_FILE: reports/status.txt\n',
                        1,
                    ),
                ),
            ):
                self.assertNotEqual(weekly_mod, weekly_base, msg=env_edit_key)
                weekly_orig.write_text(weekly_mod, encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError, msg=env_edit_key) as pe_ctx:
                    upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn(env_edit_key, str(pe_ctx.exception))
                with patch.dict(sys.modules, {"yaml": None}):
                    with self.assertRaises(upgrade.UpgradeError, msg=f"{env_edit_key}-noyaml") as pe_ny_ctx:
                        upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                    self.assertIn(env_edit_key, str(pe_ny_ctx.exception))
            weekly_orig.write_text(weekly_base, encoding="utf-8")

            # Repository-local `uses: ./.github/actions/setup` and custom third-party `uses:` steps
            # fail closed both with PyYAML and under pure-stdlib fallback instead of being dropped,
            # while standard action ref upgrades (e.g. actions/checkout@v4 -> pinned SHA) still succeed.
            for custom_uses_line, expected_uses in (
                ("      - uses: ./.github/actions/setup\n", "./.github/actions/setup"),
                ("      - uses: ./local-action\n", "./local-action"),
                ("      - name: Notify\n        uses: slackapi/slack-github-action@v1\n", "slackapi/slack-github-action"),
            ):
                weekly_uses = weekly_base.replace("    steps:\n", f"    steps:\n{custom_uses_line}", 1)
                weekly_orig.write_text(weekly_uses, encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError, msg=expected_uses) as uses_ctx:
                    upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn(expected_uses, str(uses_ctx.exception))
                with patch.dict(sys.modules, {"yaml": None}):
                    with self.assertRaises(upgrade.UpgradeError, msg=f"{expected_uses}-noyaml") as uses_ny_ctx:
                        upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                    self.assertIn(expected_uses, str(uses_ny_ctx.exception))
            weekly_old_co = re.sub(r"actions/checkout@[0-9a-f]{40}", "actions/checkout@v4", weekly_base, count=1)
            self.assertNotEqual(weekly_old_co, weekly_base)
            weekly_orig.write_text(weekly_old_co, encoding="utf-8")
            co_r, co_c = upgrade.run_upgrade(repo=sup_repo, profile="recommended", dry_run=True, no_actionlint=True)
            self.assertEqual(co_c, 0)
            self.assertEqual(next(f["status"] for f in co_r["files"] if f["path"] == ".github/workflows/weekly-status.yml"), "update")

            # Extra custom jobs (including reusable workflow `uses: ./.github/workflows/custom-check.yml`)
            # and job-level `uses:` overrides fail closed both with PyYAML and under pure-stdlib fallback.
            weekly_extra_job = weekly_base + "\n  custom-check:\n    uses: ./.github/workflows/custom-check.yml\n"
            weekly_orig.write_text(weekly_extra_job, encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as ej_ctx:
                upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertIn("custom-check", str(ej_ctx.exception))
            with patch.dict(sys.modules, {"yaml": None}):
                with self.assertRaises(upgrade.UpgradeError) as ej_ny_ctx:
                    upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn("custom-check", str(ej_ny_ctx.exception))
            weekly_job_uses = re.sub(
                r"(?s)  report:\n.*",
                "  report:\n    uses: ./.github/workflows/custom-weekly.yml\n",
                weekly_base,
                count=1,
            )
            weekly_orig.write_text(weekly_job_uses, encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as ju_ctx:
                upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertIn("job-level uses", str(ju_ctx.exception))
            with patch.dict(sys.modules, {"yaml": None}):
                with self.assertRaises(upgrade.UpgradeError) as ju_ny_ctx:
                    upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn("job-level uses", str(ju_ny_ctx.exception))

            # Customized `with:` inputs on workflow actions (e.g. `submodules: recursive` or
            # `persist-credentials: true` on `actions/checkout`) fail closed both with PyYAML
            # and under pure-stdlib fallback instead of being silently dropped.
            for with_mod, expected_key in (
                (
                    weekly_base.replace(
                        "          persist-credentials: false\n",
                        "          persist-credentials: false\n          submodules: recursive\n",
                        1,
                    ),
                    "submodules",
                ),
                (
                    weekly_base.replace(
                        "          persist-credentials: false\n",
                        "          persist-credentials: true\n",
                        1,
                    ),
                    "persist-credentials",
                ),
            ):
                self.assertNotEqual(with_mod, weekly_base, msg=expected_key)
                weekly_orig.write_text(with_mod, encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError, msg=expected_key) as wm_ctx:
                    upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn(expected_key, str(wm_ctx.exception))
                with patch.dict(sys.modules, {"yaml": None}):
                    with self.assertRaises(upgrade.UpgradeError, msg=f"{expected_key}-noyaml") as wm_ny_ctx:
                        upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                    self.assertIn(expected_key, str(wm_ny_ctx.exception))

            # Custom inline `run:` steps (named or unnamed) in managed workflows fail closed
            # both with PyYAML and under pure-stdlib fallback instead of being silently deleted.
            for run_step_yaml, expected_run_tok in (
                ('      - name: Custom check\n        run: echo "custom check"\n', "Custom check"),
                ('      - run: echo "custom check"\n', "<unnamed>"),
            ):
                weekly_run = weekly_base.replace("    steps:\n", f"    steps:\n{run_step_yaml}", 1)
                weekly_orig.write_text(weekly_run, encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError, msg=expected_run_tok) as rn_ctx:
                    upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn(expected_run_tok, str(rn_ctx.exception))
                with patch.dict(sys.modules, {"yaml": None}):
                    with self.assertRaises(upgrade.UpgradeError, msg=f"{expected_run_tok}-noyaml") as rn_ny_ctx:
                        upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                    self.assertIn(expected_run_tok, str(rn_ny_ctx.exception))

            # Modifying commands inside an existing named `run:` step (keeping its name and
            # support paths) fails closed by default (with and without PyYAML) and succeeds when
            # explicit `--replace-workflows` (`replace_workflows=True`) is passed.
            weekly_mod_body = weekly_base.replace(
                "        run: |\n",
                '        run: |\n          echo "custom pre-report hook"\n',
                1,
            )
            self.assertNotEqual(weekly_mod_body, weekly_base)
            weekly_orig.write_text(weekly_mod_body, encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as mb_ctx:
                upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertIn("Generate and post", str(mb_ctx.exception))
            self.assertIn("--replace-workflows", str(mb_ctx.exception))
            with patch.dict(sys.modules, {"yaml": None}):
                with self.assertRaises(upgrade.UpgradeError) as mb_ny_ctx:
                    upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn("Generate and post", str(mb_ny_ctx.exception))
                self.assertIn("--replace-workflows", str(mb_ny_ctx.exception))
            mb_rep_r, mb_rep_c = upgrade.run_upgrade(
                repo=sup_repo, profile="recommended", replace_workflows=True, no_actionlint=True,
            )
            self.assertEqual(mb_rep_c, 0)
            self.assertNotIn("custom pre-report hook", weekly_orig.read_text(encoding="utf-8"))

            # Trailing spaces inside a `run:` script body (e.g. heredoc content) are preserved
            # verbatim when comparing `existing` vs `rendered`, failing closed by default (with
            # and without PyYAML) and succeeding with `replace_workflows=True`.
            weekly_trail_ws = re.sub(
                r"(        run: \|\n          [^\n]+)\n",
                r"\1  \n",
                weekly_base,
                count=1,
            )
            self.assertNotEqual(weekly_trail_ws, weekly_base)
            weekly_orig.write_text(weekly_trail_ws, encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as tw_ctx:
                upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertIn("Generate and post", str(tw_ctx.exception))
            self.assertIn("--replace-workflows", str(tw_ctx.exception))
            with patch.dict(sys.modules, {"yaml": None}):
                with self.assertRaises(upgrade.UpgradeError) as tw_ny_ctx:
                    upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn("Generate and post", str(tw_ny_ctx.exception))
                self.assertIn("--replace-workflows", str(tw_ny_ctx.exception))
            tw_rep_r, tw_rep_c = upgrade.run_upgrade(
                repo=sup_repo, profile="recommended", replace_workflows=True, no_actionlint=True,
            )
            self.assertEqual(tw_rep_c, 0)
            self.assertEqual(weekly_orig.read_text(encoding="utf-8"), weekly_base)

            # Changing a multiline `run: |` literal block scalar to folded `run: >` fails closed
            # both with PyYAML and under pure-stdlib fallback (`sys.modules['yaml'] = None`),
            # and succeeds with `replace_workflows=True`.
            weekly_folded = weekly_base.replace("        run: |\n", "        run: >\n", 1)
            self.assertNotEqual(weekly_folded, weekly_base)
            weekly_orig.write_text(weekly_folded, encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as fl_ctx:
                upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertIn("Generate and post", str(fl_ctx.exception))
            with patch.dict(sys.modules, {"yaml": None}):
                with self.assertRaises(upgrade.UpgradeError) as fl_ny_ctx:
                    upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn("Generate and post", str(fl_ny_ctx.exception))
            fl_rep_r, fl_rep_c = upgrade.run_upgrade(
                repo=sup_repo, profile="recommended", replace_workflows=True, no_actionlint=True,
            )
            self.assertEqual(fl_rep_c, 0)
            self.assertEqual(weekly_orig.read_text(encoding="utf-8"), weekly_base)

            # Unquoted YAML ISO date scalars (e.g. `RELEASE_DATE: 2026-01-01` in env: or with:)
            # do not crash with TypeError during JSON/scalar normalization and fail closed cleanly.
            import datetime as _dt
            self.assertEqual(upgrade._normalize_yaml_scalar_value(_dt.date(2026, 1, 1)), "2026-01-01")
            for date_mod, date_tok in (
                (
                    weekly_base.replace("env:\n", "env:\n  RELEASE_DATE: 2026-01-01\n", 1),
                    "RELEASE_DATE",
                ),
                (
                    weekly_base.replace(
                        "          persist-credentials: false\n",
                        "          persist-credentials: false\n          release-date: 2026-01-01\n",
                        1,
                    ),
                    "release-date",
                ),
            ):
                weekly_orig.write_text(date_mod, encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError, msg=date_tok) as dt_ctx:
                    upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn(date_tok, str(dt_ctx.exception))
                with patch.dict(sys.modules, {"yaml": None}):
                    with self.assertRaises(upgrade.UpgradeError, msg=f"{date_tok}-noyaml") as dt_ny_ctx:
                        upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                    self.assertIn(date_tok, str(dt_ny_ctx.exception))
            weekly_orig.write_text(weekly_base, encoding="utf-8")

            # Customized `on:` schedule/trigger, job/step `if:` conditions, job `environment`,
            # and non-path env overrides (`NEEDS_OWNER_LABEL: custom-owner`) fail closed by default
            # (both with PyYAML and under pure-stdlib fallback) and succeed with `--replace-workflows`.
            for mod_text, expected_msg in (
                (
                    re.sub(r"(?m)^(\s*-\s*cron:\s*).*$", r'\1"0 6 * * 5"', weekly_base, count=1),
                    "on: trigger/schedule",
                ),
                (
                    weekly_base.replace(
                        "  report:\n",
                        "  report:\n    if: github.event_name == 'workflow_dispatch'\n",
                        1,
                    ),
                    "if: condition",
                ),
                (
                    weekly_base.replace(
                        "      - name: Generate and post\n",
                        "      - name: Generate and post\n        if: always()\n",
                        1,
                    ),
                    "if: condition",
                ),
                (
                    re.sub(
                        r"      - uses: actions/checkout@[0-9a-f]{40}\n",
                        "      - name: Custom checkout\n        if: always()\n        uses: actions/checkout@v4\n",
                        weekly_base,
                        count=1,
                    ),
                    "Custom checkout",
                ),
                (
                    re.sub(
                        r"(      - uses: actions/checkout@[^\n]+\n        with:\n          persist-credentials: false\n)(      - uses: actions/setup-python@[^\n]+\n        with:\n          python-version: \"3\.12\"\n)",
                        r"\2\1",
                        weekly_base,
                        count=1,
                    ),
                    "step ordering",
                ),
                (
                    weekly_base.replace(
                        "name: Code Mower weekly status\n",
                        "name: Custom Weekly Status\n",
                        1,
                    ),
                    "top-level name",
                ),
                (
                    weekly_base.replace(
                        "  report:\n",
                        "  report:\n    name: Custom Required Check Name\n",
                        1,
                    ),
                    "job 'report' name",
                ),
                (
                    weekly_base.replace(
                        "  report:\n",
                        "  report:\n    environment: production\n",
                        1,
                    ),
                    "environment",
                ),
                (
                    re.sub(
                        r"(?m)^([ \t]+NEEDS_OWNER_LABEL:\s*).*$",
                        r"\1custom-owner",
                        weekly_base,
                        count=1,
                    ),
                    "NEEDS_OWNER_LABEL",
                ),
                (
                    re.sub(
                        r'(?m)^([ \t]+NEEDS_OWNER_LABEL:\s*).*$',
                        r'\1" needs-owner "',
                        weekly_base,
                        count=1,
                    ),
                    "NEEDS_OWNER_LABEL",
                ),
                (
                    weekly_base.replace(
                        '          python-version: "3.12"\n',
                        '          python-version: " 3.12 "\n',
                        1,
                    ),
                    "python-version",
                ),
            ):
                self.assertNotEqual(mod_text, weekly_base, msg=expected_msg)
                weekly_orig.write_text(mod_text, encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError, msg=expected_msg) as st_ctx:
                    upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn(expected_msg, str(st_ctx.exception))
                self.assertIn("--replace-workflows", str(st_ctx.exception))
                with patch.dict(sys.modules, {"yaml": None}):
                    with self.assertRaises(upgrade.UpgradeError, msg=f"{expected_msg}-noyaml") as st_ny_ctx:
                        upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                    self.assertIn(expected_msg, str(st_ny_ctx.exception))
                    self.assertIn("--replace-workflows", str(st_ny_ctx.exception))
                st_rep_r, st_rep_c = upgrade.run_upgrade(
                    repo=sup_repo, profile="recommended", replace_workflows=True, no_actionlint=True,
                )
                self.assertEqual(st_rep_c, 0)
            self.assertEqual(weekly_orig.read_text(encoding="utf-8"), weekly_base)

            # Workflow-specific default cron: customizing weekly-status.yml's cron to match ANOTHER
            # workflow's default cron (builder_dispatch_cron = "*/30 * * * *") while code-mower.yml
            # configures a different weekly_cron still fails closed unless --replace-workflows is passed.
            cron_repo = _make_repo(root, "cron_specific")
            cron_cfg_path = cron_repo / "code-mower.yml"
            cron_cfg = config.load_config(cron_cfg_path)
            cron_cfg.setdefault("owner_surface", {})["weekly_cron"] = "0 9 * * 2"
            cron_cfg_path.write_text(_render_provider_catalog(cron_cfg), encoding="utf-8")
            cron_weekly = cron_repo / ".github/workflows/weekly-status.yml"
            cron_weekly.write_text(
                re.sub(
                    r"(?m)^(\s*-\s*cron:\s*).*$",
                    lambda m: f'{m.group(1)}"{init.OWNER_SURFACE_DEFAULTS["builder_dispatch_cron"]}"',
                    cron_weekly.read_text(encoding="utf-8"),
                    count=1,
                ),
                encoding="utf-8",
            )
            with self.assertRaises(upgrade.UpgradeError) as cr_ctx:
                upgrade.run_upgrade(repo=cron_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertIn("on: trigger/schedule", str(cr_ctx.exception))
            with patch.dict(sys.modules, {"yaml": None}):
                with self.assertRaises(upgrade.UpgradeError) as cr_ny_ctx:
                    upgrade.run_upgrade(repo=cron_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn("on: trigger/schedule", str(cr_ny_ctx.exception))
            cr_ok_r, cr_ok_c = upgrade.run_upgrade(
                repo=cron_repo, profile="recommended", replace_workflows=True, no_actionlint=True,
            )
            self.assertEqual(cr_ok_c, 0)
            self.assertIn("0 9 * * 2", cron_weekly.read_text(encoding="utf-8"))

            # Condition normalization preserves exact whitespace inside quoted string literals
            # (e.g. 'release  candidate' vs 'release candidate') both with PyYAML and without PyYAML.
            self.assertNotEqual(
                upgrade._normalize_cond_str("github.ref_name == 'release  candidate'"),
                upgrade._normalize_cond_str("github.ref_name == 'release candidate'"),
            )
            self.assertEqual(
                upgrade._normalize_cond_str("github.ref_name  ==\n  'release  candidate'"),
                "github.ref_name == 'release  candidate'",
            )
            cond_ex = (
                "name: C\non: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n"
                "    if: github.ref_name == 'release  candidate'\n    steps:\n      - run: echo ok\n"
            )
            cond_gen = (
                "name: C\non: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n"
                "    if: github.ref_name == 'release candidate'\n    steps:\n      - run: echo ok\n"
            )
            self.assertTrue(upgrade._find_workflow_structural_diffs(cond_ex, cond_gen, builders_explicit=False))
            with patch.dict(sys.modules, {"yaml": None}):
                self.assertTrue(upgrade._find_workflow_structural_diffs(cond_ex, cond_gen, builders_explicit=False))

            # Swapping `actions/checkout` and `actions/setup-python` (and their `with:`) between
            # two named steps is caught by `_find_workflow_structural_diffs` (both PyYAML and
            # pure-stdlib fallback), while bumping only `@ref` on a matched step stays clean.
            swap_gen = (
                "name: S\non: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - name: Step A\n        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
                "        with:\n          persist-credentials: false\n"
                "      - name: Step B\n        uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0\n"
                "        with:\n          python-version: '3.12'\n"
            )
            swap_ex = (
                "name: S\non: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - name: Step A\n        uses: actions/setup-python@v5\n"
                "        with:\n          python-version: '3.12'\n"
                "      - name: Step B\n        uses: actions/checkout@v4\n"
                "        with:\n          persist-credentials: false\n"
            )
            swap_ref_only = swap_gen.replace("3d3c42e5aac5ba805825da76410c181273ba90b1", "v4")
            swap_diffs = upgrade._find_workflow_structural_diffs(swap_ex, swap_gen, builders_explicit=False)
            self.assertTrue(any("uses" in d for d in swap_diffs), swap_diffs)
            self.assertEqual(upgrade._find_workflow_structural_diffs(swap_ref_only, swap_gen, builders_explicit=False), [])
            with patch.dict(sys.modules, {"yaml": None}):
                swap_diffs_ny = upgrade._find_workflow_structural_diffs(swap_ex, swap_gen, builders_explicit=False)
                self.assertTrue(any("uses" in d for d in swap_diffs_ny), swap_diffs_ny)
                self.assertEqual(upgrade._find_workflow_structural_diffs(swap_ref_only, swap_gen, builders_explicit=False), [])

            # Deleting a path/report env var completely from a current workflow fails closed
            # (both with PyYAML and under pure-stdlib fallback) unless --replace-workflows is
            # passed; genuine upstream additions on unmodified previous releases are recognized
            # via the packaged baseline manifest instead.
            weekly_rm_path_env = re.sub(
                r"(?m)^[ \t]+REVIEWER_VALUE_REPORT_PATH:.*\n",
                "",
                weekly_base,
                count=1,
            )
            self.assertNotEqual(weekly_rm_path_env, weekly_base)
            weekly_orig.write_text(weekly_rm_path_env, encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as rm_path_ctx:
                upgrade.run_upgrade(repo=sup_repo, profile="recommended", dry_run=True, no_actionlint=True)
            self.assertIn("REVIEWER_VALUE_REPORT_PATH", str(rm_path_ctx.exception))
            with patch.dict(sys.modules, {"yaml": None}), self.assertRaises(upgrade.UpgradeError) as rm_path_ny_ctx:
                upgrade.run_upgrade(repo=sup_repo, profile="recommended", dry_run=True, no_actionlint=True)
            self.assertIn("REVIEWER_VALUE_REPORT_PATH", str(rm_path_ny_ctx.exception))
            rep_path_r, rep_path_c = upgrade.run_upgrade(
                repo=sup_repo, profile="recommended", dry_run=True, replace_workflows=True, no_actionlint=True
            )
            self.assertEqual(rep_path_c, 0)
            self.assertEqual(next(f["status"] for f in rep_path_r["files"] if f["path"] == ".github/workflows/weekly-status.yml"), "update")
            weekly_orig.write_text(weekly_base, encoding="utf-8")

            # Scoped path env comparison: removing `CODE_MOWER_REVIEWER_SPEND_PATH` from ONE of
            # two steps in `local-cli-audit.yml` (while the other step still defines it) fails closed
            # both with PyYAML and under pure-stdlib fallback instead of passing flat-set comparison.
            local_audit = sup_repo / ".github/workflows/local-cli-audit.yml"
            local_audit_base = local_audit.read_text(encoding="utf-8")
            spend_keys = [k for k in upgrade._extract_workflow_path_env_map(local_audit_base) if k[3] == "CODE_MOWER_REVIEWER_SPEND_PATH"]
            self.assertEqual(len(spend_keys), 2)
            local_audit_one_removed = re.sub(
                r"(?m)^[ \t]+CODE_MOWER_REVIEWER_SPEND_PATH:.*\n",
                "",
                local_audit_base,
                count=1,
            )
            self.assertNotEqual(local_audit_one_removed, local_audit_base)
            local_audit.write_text(local_audit_one_removed, encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError) as sp_rm_ctx:
                upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertIn("CODE_MOWER_REVIEWER_SPEND_PATH", str(sp_rm_ctx.exception))
            with patch.dict(sys.modules, {"yaml": None}):
                with self.assertRaises(upgrade.UpgradeError) as sp_rm_ny_ctx:
                    upgrade.run_upgrade(repo=sup_repo, profile="recommended", check=True, no_actionlint=True)
                self.assertIn("CODE_MOWER_REVIEWER_SPEND_PATH", str(sp_rm_ny_ctx.exception))
            local_audit.write_text(local_audit_base, encoding="utf-8")

            # (g) Custom step `with.token` inputs (e.g. actions/checkout with custom token) fail
            # closed both with PyYAML and under pure-stdlib fallback instead of being silently dropped.
            gen_co_wf = (
                "name: Checkout\n"
                "on: push\n"
                "jobs:\n"
                "  build:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - uses: actions/checkout@v4\n"
                "      - run: echo ok\n"
            )
            ex_co_token = (
                "name: Checkout\n"
                "on: push\n"
                "jobs:\n"
                "  build:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - uses: actions/checkout@v4\n"
                "        with:\n"
                "          token: ${{ secrets.CUSTOM_CHECKOUT_TOKEN }}\n"
                "      - run: echo ok\n"
            )
            with self.assertRaises(upgrade.UpgradeError) as wt_ctx:
                upgrade._preserve_github_app_token_step(ex_co_token, gen_co_wf, ".github/workflows/co.yml")
            self.assertIn("with.token", str(wt_ctx.exception))
            with patch.dict(sys.modules, {"yaml": None}):
                with self.assertRaises(upgrade.UpgradeError) as wt_ny_ctx:
                    upgrade._preserve_github_app_token_step(ex_co_token, gen_co_wf, ".github/workflows/co.yml")
                self.assertIn("with.token", str(wt_ny_ctx.exception))
            ex_co_flow = ex_co_token.replace("        with:\n          token: ${{ secrets.CUSTOM_CHECKOUT_TOKEN }}\n", "        with: { token: ${{ secrets.CUSTOM_CHECKOUT_TOKEN }} }\n", 1)
            with patch.dict(sys.modules, {"yaml": None}):
                with self.assertRaises(upgrade.UpgradeError):
                    upgrade._preserve_github_app_token_step(ex_co_flow, gen_co_wf, ".github/workflows/co.yml")
            # Matching identical `with.token` in both existing and generated succeeds cleanly.
            merged_same_wt, ok_same_wt = upgrade._preserve_github_app_token_step(ex_co_token, ex_co_token, ".github/workflows/co.yml")
            self.assertEqual((ok_same_wt, merged_same_wt), (False, ex_co_token))

            # (h) Running upgrade from inside a target repo cwd with stale local workflows/helpers
            # always materializes from installed package templates rather than the stale cwd copy.
            cwd_repo = _make_repo(root, "cwd_stale")
            stale_gate = cwd_repo / ".github/workflows/code-mower-gate.yml"
            stale_helper = cwd_repo / "tools/audit_labeler_lib.py"
            stale_gate.write_text(stale_gate.read_text(encoding="utf-8") + "\n# stale-cwd-workflow\n", encoding="utf-8")
            stale_helper.write_text(stale_helper.read_text(encoding="utf-8") + "\n# stale-cwd-helper\n", encoding="utf-8")
            prev_cwd = Path.cwd()
            try:
                os.chdir(cwd_repo)
                cwd_r, cwd_c = upgrade.run_upgrade(repo=".", profile="recommended", no_actionlint=True)
            finally:
                os.chdir(prev_cwd)
            self.assertEqual(cwd_c, 0)
            self.assertNotIn("# stale-cwd-workflow", stale_gate.read_text(encoding="utf-8"))
            self.assertNotIn("# stale-cwd-helper", stale_helper.read_text(encoding="utf-8"))
            cwd_by_path = {f["path"]: f["status"] for f in cwd_r["files"]}
            self.assertEqual(cwd_by_path[".github/workflows/code-mower-gate.yml"], "update")
            self.assertEqual(cwd_by_path["tools/audit_labeler_lib.py"], "update")

            # (i) Unified-diff line counts skip only the leading ---/+++ file headers by position,
            # accurately counting removed `--...` lines and added `++...` lines.
            self.assertEqual(
                upgrade._count_diff_lines("keep\n--removed-flag\nold\n", "keep\n++added-marker\nnew\n"),
                (2, 2),
            )
            self.assertEqual(upgrade._count_diff_lines("same\n", "same\n"), (0, 0))
            diff_repo = _make_repo(root, "diff_counts")
            diff_gate = diff_repo / ".github/workflows/code-mower-gate.yml"
            diff_gate.write_text("---\n" + diff_gate.read_text(encoding="utf-8"), encoding="utf-8")
            diff_smoke = diff_repo / "smoke-tests.sh"
            diff_smoke.write_text("#!/usr/bin/env bash\n--stale-marker\n", encoding="utf-8")
            diff_r, diff_c = upgrade.run_upgrade(repo=diff_repo, profile="recommended", dry_run=True, replace_wrappers=True, no_actionlint=True)
            self.assertEqual(diff_c, 0)
            gate_entry = next(f for f in diff_r["files"] if f["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertEqual((gate_entry["status"], gate_entry["added_lines"], gate_entry["removed_lines"]), ("update", 0, 1))
            smoke_entry = next(f for f in diff_r["files"] if f["path"] == "smoke-tests.sh")
            self.assertEqual(smoke_entry["status"], "update")
            self.assertEqual(smoke_entry["removed_lines"], 1)

            # (j) Existing known managed workflows excluded from the new plan (e.g. removed lane
            # workflows like gemini-audit.yml or devin-audit-bridge.yml containing Code Mower
            # ownership evidence) are reported in `obsolete_managed_workflows` and text output,
            # left intact on disk (never auto-deleted), cause `--check` to exit EXIT_DRIFT with
            # status "drift", and never flag unrelated user workflows (even if named
            # `dependency-audit.yml` or `access-reviewer.yml`).
            obs_repo = _make_repo(root, "obsolete_wfs")
            obs_gemini = obs_repo / ".github/workflows/gemini-audit.yml"
            obs_devin = obs_repo / ".github/workflows/devin-audit-bridge.yml"
            user_ci = obs_repo / ".github/workflows/my-ci.yml"
            user_dep_audit = obs_repo / ".github/workflows/dependency-audit.yml"
            user_acc_rev = obs_repo / ".github/workflows/access-reviewer.yml"
            cm_stub_wf = "# Code Mower workflow template: retired lane\nname: Code Mower retired lane\non: workflow_dispatch\njobs:\n  run:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n"
            user_stub_wf = "name: User CI\non: workflow_dispatch\njobs:\n  run:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n"
            obs_gemini.write_text(cm_stub_wf, encoding="utf-8")
            obs_devin.write_text(cm_stub_wf, encoding="utf-8")
            user_ci.write_text(user_stub_wf, encoding="utf-8")
            user_dep_audit.write_text(user_stub_wf, encoding="utf-8")
            user_acc_rev.write_text(user_stub_wf, encoding="utf-8")
            obs_r, obs_c = upgrade.run_upgrade(repo=obs_repo, profile="recommended", no_actionlint=True)
            self.assertEqual(obs_c, 0)
            expected_obs = [".github/workflows/devin-audit-bridge.yml", ".github/workflows/gemini-audit.yml"]
            self.assertEqual(obs_r["obsolete_managed_workflows"], expected_obs)
            self.assertTrue(obs_gemini.is_file())
            self.assertTrue(obs_devin.is_file())
            self.assertTrue(user_ci.is_file())
            self.assertTrue(user_dep_audit.is_file())
            self.assertTrue(user_acc_rev.is_file())
            obs_txt = upgrade.render_upgrade_text(obs_r)
            self.assertIn("Obsolete managed workflows (review/remove manually):", obs_txt)
            self.assertIn(".github/workflows/gemini-audit.yml", obs_txt)
            self.assertNotIn("my-ci.yml", obs_txt)
            self.assertNotIn("dependency-audit.yml", obs_txt)
            self.assertNotIn("access-reviewer.yml", obs_txt)
            obs_chk_r, obs_chk_c = upgrade.run_upgrade(repo=obs_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((obs_chk_c, obs_chk_r["status"], obs_chk_r["obsolete_managed_workflows"]), (upgrade.EXIT_DRIFT, "drift", expected_obs))
            obs_gemini.unlink()
            obs_devin.unlink()
            clean_chk_r, clean_chk_c = upgrade.run_upgrade(repo=obs_repo, profile="recommended", check=True, no_actionlint=True)
            self.assertEqual((clean_chk_c, clean_chk_r["status"], clean_chk_r["obsolete_managed_workflows"]), (0, "ok", []))

            # (k) Multi-profile repo initialized with a thin reusable gate caller (`--reusable-gate`)
            # on a non-default profile automatically infers `with.lane_profile` during `run_upgrade()`
            # without `--profile`, preserves the thin caller + `.code-mower/AGENT_RULES.md`, and fails
            # closed if `with.lane_profile` references an unknown profile.
            thin_repo = root / "thin_reusable_profile"
            thin_repo.mkdir()
            thin_cfg = config.load_config(EXAMPLE_CONFIG)
            thin_cfg["profiles"]["secondary"] = copy.deepcopy(thin_cfg["profiles"]["recommended"])
            (thin_repo / "code-mower.yml").write_text(_render_provider_catalog(thin_cfg), encoding="utf-8")
            thin_plan = init.render_init_plan(
                thin_cfg,
                profile_id="secondary",
                config_path=str(thin_repo / "code-mower.yml"),
                package_command="code-mower",
                reusable_gate_ref="v1.8.0",
                source_kind="explicit_repository_config",
            )
            with tempfile.TemporaryDirectory() as stage_tmp:
                stage = Path(stage_tmp)
                init.apply_init_plan(thin_plan, stage, source_root=ROOT)
                for entry in thin_plan.data["generated_files"]:
                    rel = str(entry["path"])
                    if rel == "code-mower.yml":
                        continue
                    dst = thin_repo / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(stage / rel, dst)
            thin_gate = thin_repo / ".github/workflows/code-mower-gate.yml"
            thin_rules = thin_repo / ".code-mower/AGENT_RULES.md"
            self.assertTrue(thin_rules.is_file())
            thin_gate_before = thin_gate.read_text(encoding="utf-8")
            thin_rules_before = thin_rules.read_text(encoding="utf-8")
            self.assertIn('lane_profile: "secondary"', thin_gate_before)
            self.assertIn('runtime_ref: "v1.8.0"', thin_gate_before)
            thin_r, thin_c = upgrade.run_upgrade(repo=thin_repo, check=True, no_actionlint=True)
            self.assertEqual((thin_c, thin_r["profile"], thin_r["summary"]["updated"]), (0, "secondary", 0))
            self.assertEqual(thin_gate.read_text(encoding="utf-8"), thin_gate_before)
            self.assertEqual(thin_rules.read_text(encoding="utf-8"), thin_rules_before)
            # Unknown `with.lane_profile` fails closed with UpgradeError.
            thin_gate.write_text(
                thin_gate_before.replace('lane_profile: "secondary"', 'lane_profile: "nonexistent-profile"', 1),
                encoding="utf-8",
            )
            with self.assertRaises(upgrade.UpgradeError) as unk_prof_ctx:
                upgrade.run_upgrade(repo=thin_repo, check=True, no_actionlint=True)
            self.assertIn("nonexistent-profile", str(unk_prof_ctx.exception))

    def test_workflow_baselines_manifest_integrity_and_safe_mismatch(self) -> None:
        pkg_root = Path(upgrade.__file__).resolve().parent
        baselines = upgrade._load_workflow_baselines(ROOT, pkg_root)
        self.assertEqual(baselines.get("schema_version"), 1)
        templates = baselines.get("templates")
        self.assertIsInstance(templates, dict)
        self.assertIn("local-audit-publication.yml.j2", templates)
        self.assertIn("code-mower-gate.yml.j2", templates)

        wf_dir = ROOT / "src" / "code_mower" / "templates" / "workflows"
        for tmpl_name, chain in sorted(templates.items()):
            tmpl_path = wf_dir / tmpl_name
            self.assertTrue(tmpl_path.is_file(), f"missing template {tmpl_name}")
            current_raw = tmpl_path.read_text(encoding="utf-8")
            reconstructed = upgrade._reconstruct_prior_workflow_templates(tmpl_name, current_raw, baselines)
            self.assertEqual(
                len(reconstructed),
                len(chain),
                f"expected all {len(chain)} baseline versions for {tmpl_name} to reconstruct cleanly",
            )
            for (ver, text), step in zip(reconstructed, chain, strict=True):
                self.assertEqual(ver, step["version"])
                self.assertEqual(
                    hashlib.sha256(text.encode("utf-8")).hexdigest(),
                    step["target_sha256"],
                    f"SHA-256 mismatch for {tmpl_name}@{ver}",
                )

        # If a future release modifies a template without updating the baseline manifest,
        # reconstruction fails safely (returns empty list) without raising.
        self.assertEqual(
            upgrade._reconstruct_prior_workflow_templates(
                "local-audit-publication.yml.j2",
                "# drifted future template\n",
                baselines,
            ),
            [],
        )

    def test_v1140_app_token_bump_upgrades_without_overrides(self) -> None:
        pkg_root = Path(upgrade.__file__).resolve().parent
        baselines = upgrade._load_workflow_baselines(ROOT, pkg_root)
        wf_dir = ROOT / "src" / "code_mower" / "templates" / "workflows"
        new_pin = "actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc"
        path_to_tmpl = {
            ".github/workflows/code-mower-gate.yml": "code-mower-gate.yml.j2",
            ".github/workflows/code-mower-gate-health.yml": "code-mower-gate-health.yml.j2",
            ".github/workflows/local-audit-request.yml": "local-audit-request.yml.j2",
            ".github/workflows/local-cli-audit.yml": "self-hosted-local-audit.yml.j2",
            ".github/workflows/codex-audit-labeler.yml": "trailer-comment-labeler.yml.j2",
            ".github/workflows/claude-audit-labeler.yml": "trailer-comment-labeler.yml.j2",
        }
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp), "v1140_app_token_upgrade")
            cfg = config.load_config(repo / "code-mower.yml")
            plan = init.render_init_plan(cfg, profile_id="recommended", config_path="code-mower.yml", package_command="code-mower", repo_root=repo, source_kind="explicit_repository_config")
            entries = {str(e["path"]): e for e in plan.data["generated_files"]}
            for rel, tmpl in path_to_tmpl.items():
                priors = dict(upgrade._reconstruct_prior_workflow_templates(tmpl, (wf_dir / tmpl).read_text(encoding="utf-8"), baselines))
                self.assertIn("v1.14.0", priors, tmpl)
                prior_rendered = upgrade._render_workflow_template_text(init, priors["v1.14.0"], entries[rel], prior_version="v1.14.0", baselines=baselines)
                self.assertNotIn(new_pin, prior_rendered, rel)
                (repo / rel).write_text(prior_rendered, encoding="utf-8")

            res, code = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
            self.assertEqual(code, 0)
            self.assertEqual(res.get("preserved_overrides"), [])
            for rel in path_to_tmpl:
                upgraded = (repo / rel).read_text(encoding="utf-8")
                self.assertIn(new_pin, upgraded, rel)
            self.assertEqual((repo / ".github/workflows/local-cli-audit.yml").read_text(encoding="utf-8").count(new_pin), 2)

    def test_customized_app_token_step_upgrade_preserves_proxy_env(self) -> None:
        new_pin = "actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc"
        gen_wf = (
            "name: Gate\non: push\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
            f"      - id: app-token\n        uses: {new_pin}\n        env:\n          NODE_USE_ENV_PROXY: \"1\"\n"
            "        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n"
            "      - name: Run\n        env:\n          GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}\n        run: echo ok\n"
        )
        old_uses = "actions/create-github-app-token@0000000000000000000000000000000000000000"

        # (1) Customized step without env: receives NODE_USE_ENV_PROXY: "1" and is idempotent.
        ex_no_env = (
            "name: Gate\non: push\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
            f"      - uses: {old_uses}\n"
            "        id: app-token\n"
            "        with:\n          app-id: ${{ secrets.CUSTOM_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n"
            "      - name: Run\n        env:\n          GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}\n        run: echo ok\n"
        )
        m1, ok1 = upgrade._preserve_github_app_token_step(ex_no_env, gen_wf, ".github/workflows/code-mower-gate.yml")
        self.assertTrue(ok1)
        p1 = yaml.safe_load(m1)["jobs"]["gate"]["steps"][0]
        self.assertEqual(p1["uses"], new_pin)
        self.assertEqual(p1["env"], {"NODE_USE_ENV_PROXY": "1"})
        self.assertEqual(p1["with"]["app-id"], "${{ secrets.CUSTOM_APP_ID }}")
        m1_again, _ = upgrade._preserve_github_app_token_step(m1, gen_wf, ".github/workflows/code-mower-gate.yml")
        self.assertEqual(m1_again, m1)

        # (2) Existing block env merges NODE_USE_ENV_PROXY without clobbering custom keys.
        ex_block_env = ex_no_env.replace(
            "        with:\n",
            '        env:\n          CUSTOM_FLAG: "yes"\n        with:\n',
            1,
        )
        m2, _ = upgrade._preserve_github_app_token_step(ex_block_env, gen_wf, ".github/workflows/code-mower-gate.yml")
        p2 = yaml.safe_load(m2)["jobs"]["gate"]["steps"][0]
        self.assertEqual(p2["env"], {"NODE_USE_ENV_PROXY": "1", "CUSTOM_FLAG": "yes"})

        # (3) Existing single-line/multi-line flow env, apostrophes in plain values,
        # quoted/escaped keys, empty env:, and YAML scalars evaluating to 1/"1".
        for raw_env, expected_env in (
            ('        env: {CUSTOM_FLAG: "yes"} # keep\n', {"CUSTOM_FLAG": "yes", "NODE_USE_ENV_PROXY": "1"}),
            ('        env: &ae\n          CUSTOM_FLAG: "yes"\n', {"CUSTOM_FLAG": "yes", "NODE_USE_ENV_PROXY": "1"}),
            ('        env: &aef {CUSTOM_FLAG: "yes"}\n', {"CUSTOM_FLAG": "yes", "NODE_USE_ENV_PROXY": "1"}),
            ("        env: {}\n", {"NODE_USE_ENV_PROXY": "1"}),
            ("        env:\n", {"NODE_USE_ENV_PROXY": "1"}),
            ('        env: {NOTE: "NODE_USE_ENV_PROXY: 1"}\n', {"NOTE": "NODE_USE_ENV_PROXY: 1", "NODE_USE_ENV_PROXY": "1"}),
            ("        env: {NOTE: don't break}\n", {"NOTE": "don't break", "NODE_USE_ENV_PROXY": "1"}),
            ("        env: {\n          NOTE: don't break\n        }\n", {"NOTE": "don't break", "NODE_USE_ENV_PROXY": "1"}),
            ('        env:\n          {CUSTOM_FLAG: "yes"}\n', {"CUSTOM_FLAG": "yes", "NODE_USE_ENV_PROXY": "1"}),
            ('        env:\n          NODE_USE_ENV_PROXY: "1"\n', {"NODE_USE_ENV_PROXY": "1"}),
            ('        env:\n          "\\x4eODE_USE_ENV_PROXY": "1"\n', {"NODE_USE_ENV_PROXY": "1"}),
            ("        env:\n          NODE_USE_ENV_PROXY: |-\n            1\n", {"NODE_USE_ENV_PROXY": "1"}),
            ("        env: {NODE_USE_ENV_PROXY: 1}\n", {"NODE_USE_ENV_PROXY": 1}),
        ):
            ex_case = ex_no_env.replace("        with:\n", f"{raw_env}        with:\n", 1)
            merged, _ = upgrade._preserve_github_app_token_step(ex_case, gen_wf, ".github/workflows/code-mower-gate.yml")
            self.assertEqual(yaml.safe_load(merged)["jobs"]["gate"]["steps"][0]["env"], expected_env, raw_env)

        # (3b) Quoted uses key/value, inline comment spacing, and workflow YAML aliases stay valid.
        ex_quoted_uses = ex_no_env.replace(f"- uses: {old_uses}", f'- "uses": "{old_uses}" # v2.2.2')
        mq, _ = upgrade._preserve_github_app_token_step(ex_quoted_uses, gen_wf, ".github/workflows/code-mower-gate.yml")
        self.assertIn(f'- "uses": "{new_pin}" # v2.2.2', mq)
        pq = yaml.safe_load(mq)["jobs"]["gate"]["steps"][0]
        self.assertEqual((pq["uses"], pq["env"]), (new_pin, {"NODE_USE_ENV_PROXY": "1"}))
        ex_alias = (
            "name: Gate\nx-app-id: &aid ${{ secrets.CUSTOM_APP_ID }}\non: push\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
            f"      - uses: {old_uses} # v2\n        id: app-token\n        with:\n          app-id: *aid\n          private-key: ${{{{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}}}\n"
            "      - name: Run\n        env:\n          GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}\n        run: echo ok\n"
        )
        gen_alias = gen_wf.replace("name: Gate\n", "name: Gate\nx-app-id: &aid ${{ secrets.CUSTOM_APP_ID }}\n", 1)
        ma, _ = upgrade._preserve_github_app_token_step(ex_alias, gen_alias, ".github/workflows/code-mower-gate.yml")
        self.assertIn(f"- uses: {new_pin} # v2", ma)
        self.assertEqual(yaml.safe_load(ma)["jobs"]["gate"]["steps"][0]["env"], {"NODE_USE_ENV_PROXY": "1"})
        # Aliased env anchor must fail closed rather than leaking NODE_USE_ENV_PROXY to other steps.
        ex_shared_anchor = ex_no_env.replace(
            "        with:\n", '        env: &ae\n          CUSTOM_FLAG: "yes"\n        with:\n', 1
        ).replace("        run: echo ok\n", "        run: echo ok\n      - name: Other\n        env: *ae\n        run: echo other\n", 1)
        with self.assertRaises(upgrade.UpgradeError):
            upgrade._preserve_github_app_token_step(ex_shared_anchor, gen_wf, ".github/workflows/code-mower-gate.yml")

        # Trailing-line clipped block scalar (missing trailing newline) and stdlib escaped env key fail closed.
        ex_end_clipped = ex_no_env.replace(
            "          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n",
            "          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n        env:\n          NODE_USE_ENV_PROXY: |\n            1\n",
            1,
        )
        with self.assertRaises(upgrade.UpgradeError):
            upgrade._preserve_github_app_token_step(ex_end_clipped, gen_wf, ".github/workflows/code-mower-gate.yml")
        ex_esc_env = ex_no_env.replace("        with:\n", '        "\\x65nv":\n          CUSTOM_FLAG: "yes"\n        with:\n', 1)
        with patch.dict(sys.modules, {"yaml": None}), self.assertRaises(upgrade.UpgradeError):
            upgrade._preserve_github_app_token_step(ex_esc_env, gen_wf, ".github/workflows/code-mower-gate.yml")
        with patch.dict(sys.modules, {"yaml": None}):
            ms1, _ = upgrade._preserve_github_app_token_step(ex_no_env.replace("        with:\n", "        env: {}\n        with:\n", 1), gen_wf, ".github/workflows/code-mower-gate.yml")
            ms2, _ = upgrade._preserve_github_app_token_step(ms1, gen_wf, ".github/workflows/code-mower-gate.yml")
            self.assertEqual(ms2, ms1)
        for bad_env in (
            "        env: ${{ vars.CUSTOM_ENV }}\n",
            '        env:\n          NODE_USE_ENV_PROXY: "0"\n',
            '        env:\n          "\\x4eODE_USE_ENV_PROXY": "0"\n',
            "        env:\n          NODE_USE_ENV_PROXY: true\n",
            "        env:\n          NODE_USE_ENV_PROXY: 0x1\n",
            "        env:\n          NODE_USE_ENV_PROXY: +1\n",
            "        env:\n          NODE_USE_ENV_PROXY: |\n            1\n",
            '        env: {NODE_USE_ENV_PROXY: "0"}\n',
            '        env: {CUSTOM_FLAG: "yes"\n',
        ):
            ex_bad_env = ex_no_env.replace("        with:\n", f"{bad_env}        with:\n", 1)
            with self.subTest(bad_env=bad_env.strip()), self.assertRaises(upgrade.UpgradeError):
                upgrade._preserve_github_app_token_step(ex_bad_env, gen_wf, ".github/workflows/code-mower-gate.yml")

    def test_upgrade_distinguishes_previous_release_workflows_from_local_customizations(self) -> None:
        pkg_root = Path(upgrade.__file__).resolve().parent
        baselines = upgrade._load_workflow_baselines(ROOT, pkg_root)
        wf_dir = ROOT / "src" / "code_mower" / "templates" / "workflows"

        pub_priors = dict(
            upgrade._reconstruct_prior_workflow_templates(
                "local-audit-publication.yml.j2",
                (wf_dir / "local-audit-publication.yml.j2").read_text(encoding="utf-8"),
                baselines,
            )
        )
        gate_priors = dict(
            upgrade._reconstruct_prior_workflow_templates(
                "code-mower-gate.yml.j2",
                (wf_dir / "code-mower-gate.yml.j2").read_text(encoding="utf-8"),
                baselines,
            )
        )
        req_priors = dict(
            upgrade._reconstruct_prior_workflow_templates(
                "local-audit-request.yml.j2",
                (wf_dir / "local-audit-request.yml.j2").read_text(encoding="utf-8"),
                baselines,
            )
        )
        self.assertIn("v1.17.0", pub_priors)
        self.assertIn("needs: [publish, receipt]", pub_priors["v1.17.0"])
        self.assertIn("v1.6.2", pub_priors)
        self.assertIn("needs: receipt", pub_priors["v1.6.2"])
        self.assertIn("v1.7.0", gate_priors)
        self.assertIn("v1.6.2", req_priors)
        local_audit_priors = dict(
            upgrade._reconstruct_prior_workflow_templates(
                "self-hosted-local-audit.yml.j2",
                (wf_dir / "self-hosted-local-audit.yml.j2").read_text(encoding="utf-8"),
                baselines,
            )
        )
        stale_priors = dict(
            upgrade._reconstruct_prior_workflow_templates(
                "review-clear-stale.yml.j2",
                (wf_dir / "review-clear-stale.yml.j2").read_text(encoding="utf-8"),
                baselines,
            )
        )
        self.assertIn("v1.6.2", local_audit_priors)
        self.assertIn("v1.6.1", stale_priors)

        for mode_label, extra_ctx in (
            ("pyyaml", None),
            ("stdlib_no_yaml", patch.dict(sys.modules, {"yaml": None})),
        ):
            with self.subTest(mode=mode_label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = _make_repo(root, f"prev_release_{mode_label}")
                cfg = config.load_config(repo / "code-mower.yml")
                plan = init.render_init_plan(
                    cfg,
                    profile_id="recommended",
                    config_path="code-mower.yml",
                    package_command="code-mower",
                    repo_root=repo,
                    source_kind="explicit_repository_config",
                )
                entries = {str(e["path"]): e for e in plan.data["generated_files"]}

                pub_path = repo / ".github/workflows/local-audit-publication.yml"
                gate_path = repo / ".github/workflows/code-mower-gate.yml"
                req_path = repo / ".github/workflows/local-audit-request.yml"
                local_audit_path = repo / ".github/workflows/local-cli-audit.yml"
                stale_path = repo / ".github/workflows/codex-clear-stale.yml"
                head_pub = pub_path.read_text(encoding="utf-8")
                head_gate = gate_path.read_text(encoding="utf-8")
                head_req = req_path.read_text(encoding="utf-8")
                head_local_audit = local_audit_path.read_text(encoding="utf-8")
                head_stale = stale_path.read_text(encoding="utf-8")
                self.assertIn("id: receipt", head_pub)
                self.assertNotIn("needs: [publish, receipt]", head_pub)

                v1170_pub = upgrade._render_workflow_template_text(
                    init, pub_priors["v1.17.0"], entries[".github/workflows/local-audit-publication.yml"]
                )
                v162_pub = upgrade._render_workflow_template_text(
                    init, pub_priors["v1.6.2"], entries[".github/workflows/local-audit-publication.yml"]
                )
                v170_gate = upgrade._render_workflow_template_text(
                    init, gate_priors["v1.7.0"], entries[".github/workflows/code-mower-gate.yml"]
                )
                v162_req = upgrade._render_workflow_template_text(
                    init, req_priors["v1.6.2"], entries[".github/workflows/local-audit-request.yml"]
                )
                v162_local_audit = upgrade._render_workflow_template_text(
                    init,
                    local_audit_priors["v1.6.2"],
                    entries[".github/workflows/local-cli-audit.yml"],
                    prior_version="v1.6.2",
                    baselines=baselines,
                )
                self.assertIn("recompute_gate:", v162_local_audit)
                self.assertIn("GH_TOKEN: ${{ github.token }}", v162_local_audit)
                self.assertNotIn("actions/create-github-app-token", v162_local_audit)
                v161_stale = upgrade._render_workflow_template_text(
                    init,
                    stale_priors["v1.6.1"],
                    entries[".github/workflows/codex-clear-stale.yml"],
                    prior_version="v1.6.1",
                    baselines=baselines,
                )
                self.assertIn("contents: read", v161_stale)

                # (1) Unmodified v1.6.2 local-audit-publication.yml, v1.7.0 code-mower-gate.yml,
                # v1.6.2 local-audit-request.yml, v1.6.2 local-cli-audit.yml (with v1.6.2
                # recompute_gate fragment), and v1.6.1 codex-clear-stale.yml all upgrade cleanly
                # WITHOUT --replace-workflows and with ZERO bogus preserved_overrides.
                pub_path.write_text(v162_pub, encoding="utf-8")
                gate_path.write_text(v170_gate, encoding="utf-8")
                req_path.write_text(v162_req, encoding="utf-8")
                local_audit_path.write_text(v162_local_audit, encoding="utf-8")
                stale_path.write_text(v161_stale, encoding="utf-8")
                if extra_ctx is not None:
                    with extra_ctx:
                        res, code = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                else:
                    res, code = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertEqual(code, 0)
                self.assertEqual(res.get("preserved_overrides"), [])
                self.assertEqual(pub_path.read_text(encoding="utf-8"), head_pub)
                self.assertEqual(gate_path.read_text(encoding="utf-8"), head_gate)
                self.assertEqual(req_path.read_text(encoding="utf-8"), head_req)
                self.assertEqual(local_audit_path.read_text(encoding="utf-8"), head_local_audit)
                self.assertEqual(stale_path.read_text(encoding="utf-8"), head_stale)

                # (1b) Unmodified v1.17.0 3-job local-audit-publication.yml also collapses cleanly
                # to the 1-job HEAD workflow without --replace-workflows or overrides.
                pub_path.write_text(v1170_pub, encoding="utf-8")
                if extra_ctx is not None:
                    with extra_ctx:
                        v1170_res, v1170_code = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                else:
                    v1170_res, v1170_code = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertEqual((v1170_code, v1170_res.get("preserved_overrides")), (0, []))
                self.assertEqual(pub_path.read_text(encoding="utf-8"), head_pub)

                # (2) A v1.6.2 workflow with a supported custom top-level permissions block upgrades
                # cleanly to 1-job HEAD, preserving the custom key while upgrading unchanged contents: read -> write.
                v162_pub_custom_perm = v162_pub.replace(
                    "permissions:\n  contents: read\n",
                    "permissions:\n  contents: read\n  statuses: write\n",
                    1,
                )
                self.assertNotEqual(v162_pub_custom_perm, v162_pub)
                pub_path.write_text(v162_pub_custom_perm, encoding="utf-8")
                if extra_ctx is not None:
                    with extra_ctx:
                        perm_res, perm_code = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                else:
                    perm_res, perm_code = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertEqual(perm_code, 0)
                upgraded_pub = pub_path.read_text(encoding="utf-8")
                self.assertIn("id: receipt", upgraded_pub)
                self.assertIn("contents: write", upgraded_pub)
                self.assertIn("statuses: write", upgraded_pub)
                self.assertTrue(
                    any(ov.get("kind") == "workflow_permissions" for ov in perm_res.get("preserved_overrides") or [])
                )
                # Custom top-level or jobs.publish permissions without contents: write on a prior
                # 3-job workflow must fail closed rather than silently disabling 1-job labeler dispatch.
                for bad_pub in (
                    v1170_pub.replace("permissions:\n  contents: read\n", "permissions:\n  contents: none\n", 1),
                    v1170_pub.replace("permissions:\n  contents: read\n", "permissions:\n", 1),
                    v1170_pub.replace(
                        "    runs-on: ubuntu-latest\n",
                        "    runs-on: ubuntu-latest\n    permissions:\n      contents: read\n      actions: read\n      pull-requests: write\n      issues: write\n",
                        1,
                    ),
                ):
                    pub_path.write_text(bad_pub, encoding="utf-8")
                    if extra_ctx is not None:
                        with extra_ctx, self.assertRaisesRegex(upgrade.UpgradeError, "without contents: write"):
                            upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                    else:
                        with self.assertRaisesRegex(upgrade.UpgradeError, "without contents: write"):
                            upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                pub_path.write_text(head_pub, encoding="utf-8")

                # (2b) Upgrading a v1.6.2 code-mower-gate.yml with BOTH unchanged upstream
                # GH_TOKEN: ${{ github.token }} AND a locally customized
                # CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CUSTOM_MERGE_PAT }} preserves ONLY
                # CUSTOM_MERGE_PAT while upgrading GH_TOKEN to the new App-token default.
                self.assertIn("v1.6.2", gate_priors)
                v162_gate = upgrade._render_workflow_template_text(
                    init, gate_priors["v1.6.2"], entries[".github/workflows/code-mower-gate.yml"]
                )
                v162_gate_custom_merge = v162_gate.replace(
                    "CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CODE_MOWER_GATE_AUTOMERGE_TOKEN || secrets.DISPATCH_TOKEN || '' }}",
                    "CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CUSTOM_MERGE_PAT }}",
                    1,
                )
                self.assertNotEqual(v162_gate_custom_merge, v162_gate)
                gate_path.write_text(v162_gate_custom_merge, encoding="utf-8")
                if extra_ctx is not None:
                    with extra_ctx:
                        tok_res, tok_code = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                else:
                    tok_res, tok_code = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertEqual(tok_code, 0)
                upgraded_gate = gate_path.read_text(encoding="utf-8")
                self.assertIn("CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CUSTOM_MERGE_PAT }}", upgraded_gate)
                self.assertEqual(
                    upgraded_gate.count("GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}"),
                    2,
                )
                self.assertNotIn("GH_TOKEN: ${{ github.token }}", upgraded_gate)
                tok_ovs = [ov for ov in tok_res.get("preserved_overrides") or [] if ov.get("path") == ".github/workflows/code-mower-gate.yml"]
                self.assertEqual(len(tok_ovs), 1, tok_ovs)
                self.assertEqual(tok_ovs[0]["field"], "CODE_MOWER_GATE_AUTOMERGE_TOKEN")
                gate_path.write_text(head_gate, encoding="utf-8")

                # (3) Real local customizations inside a v1.6.2 workflow STILL fail closed unless
                # --replace-workflows is passed.
                mutations = (
                    ("custom_needs", v162_pub.replace("needs: receipt", "needs: custom", 1)),
                    (
                        "custom_env",
                        v162_pub.replace(
                            "GH_TOKEN: ${{ github.token }}\n",
                            "GH_TOKEN: ${{ github.token }}\n          CUSTOM_FLAG: '1'\n",
                            1,
                        ),
                    ),
                    (
                        "custom_run",
                        v162_pub.replace(
                            "run: python3 tools/audit_publication.py publish",
                            "run: |\n          echo custom-step\n          python3 tools/audit_publication.py publish",
                            1,
                        ),
                    ),
                )
                for mut_name, mut_body in mutations:
                    self.assertNotEqual(mut_body, v162_pub, mut_name)
                    pub_path.write_text(mut_body, encoding="utf-8")
                    if extra_ctx is not None:
                        with extra_ctx, self.assertRaises(upgrade.UpgradeError, msg=mut_name):
                            upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                    else:
                        with self.assertRaises(upgrade.UpgradeError, msg=mut_name):
                            upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                    # Passing --replace-workflows explicitly allows overwriting the customized workflow.
                    if extra_ctx is not None:
                        with extra_ctx:
                            _, rep_code = upgrade.run_upgrade(
                                repo=repo,
                                profile="recommended",
                                replace_workflows=True,
                                no_actionlint=True,
                            )
                    else:
                        _, rep_code = upgrade.run_upgrade(
                            repo=repo,
                            profile="recommended",
                            replace_workflows=True,
                            no_actionlint=True,
                        )
                    self.assertEqual(rep_code, 0, mut_name)
                    self.assertEqual(pub_path.read_text(encoding="utf-8"), head_pub, mut_name)

    def test_upgrade_fails_closed_on_removed_workflow_step_or_job(self) -> None:
        for mode_label, extra_ctx in (
            ("pyyaml", None),
            ("stdlib_no_yaml", patch.dict(sys.modules, {"yaml": None})),
        ):
            with self.subTest(mode=mode_label), tempfile.TemporaryDirectory() as tmp:
                repo = _make_repo(Path(tmp), f"removed_step_job_{mode_label}")
                weekly_path = repo / ".github/workflows/weekly-status.yml"
                orig_weekly = weekly_path.read_text(encoding="utf-8")
                no_setup_py = re.sub(
                    r"(?m)^      - uses: actions/setup-python@[^\n]+\n        with:\n          python-version: \"3\.12\"\n",
                    "",
                    orig_weekly,
                    count=1,
                )
                self.assertNotEqual(no_setup_py, orig_weekly)
                weekly_path.write_text(no_setup_py, encoding="utf-8")

                # Removing a non-App-token step fails closed by default.
                if extra_ctx is not None:
                    with extra_ctx, self.assertRaises(upgrade.UpgradeError) as step_ctx:
                        upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                else:
                    with self.assertRaises(upgrade.UpgradeError) as step_ctx:
                        upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertIn("step 'report:uses:actions/setup-python' (removed)", str(step_ctx.exception))

                # Passing --replace-workflows restores the workflow cleanly.
                if extra_ctx is not None:
                    with extra_ctx:
                        _, rep_code = upgrade.run_upgrade(
                            repo=repo,
                            profile="recommended",
                            replace_workflows=True,
                            no_actionlint=True,
                        )
                else:
                    _, rep_code = upgrade.run_upgrade(
                        repo=repo,
                        profile="recommended",
                        replace_workflows=True,
                        no_actionlint=True,
                    )
                self.assertEqual(rep_code, 0)
                self.assertEqual(weekly_path.read_text(encoding="utf-8"), orig_weekly)

                # Removing a job from a multi-job workflow also fails closed by default
                # and succeeds with --replace-workflows.
                local_audit_path = repo / ".github/workflows/local-cli-audit.yml"
                orig_local_audit = local_audit_path.read_text(encoding="utf-8")
                no_recompute = re.sub(
                    r"(?ms)^  recompute_gate:\n.*",
                    "",
                    orig_local_audit,
                    count=1,
                )
                self.assertNotEqual(no_recompute, orig_local_audit)
                local_audit_path.write_text(no_recompute, encoding="utf-8")
                if extra_ctx is not None:
                    with extra_ctx:
                        struct_diffs = upgrade._find_workflow_structural_diffs(
                            no_recompute, orig_local_audit, builders_explicit=False
                        )
                        with self.assertRaises(upgrade.UpgradeError):
                            upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                else:
                    struct_diffs = upgrade._find_workflow_structural_diffs(
                        no_recompute, orig_local_audit, builders_explicit=False
                    )
                    with self.assertRaises(upgrade.UpgradeError):
                        upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertIn("job 'recompute_gate' (removed)", struct_diffs)

                if extra_ctx is not None:
                    with extra_ctx:
                        _, rep_job_code = upgrade.run_upgrade(
                            repo=repo,
                            profile="recommended",
                            replace_workflows=True,
                            no_actionlint=True,
                        )
                else:
                    _, rep_job_code = upgrade.run_upgrade(
                        repo=repo,
                        profile="recommended",
                        replace_workflows=True,
                        no_actionlint=True,
                    )
                self.assertEqual(rep_job_code, 0)
                self.assertEqual(local_audit_path.read_text(encoding="utf-8"), orig_local_audit)

                # Removing a step `with:` input (e.g. `python-version` from actions/setup-python)
                # fails closed by default and succeeds with --replace-workflows.
                no_py_ver = re.sub(
                    r"(?m)^        with:\n          python-version: \"3\.12\"\n",
                    "",
                    orig_weekly,
                    count=1,
                )
                self.assertNotEqual(no_py_ver, orig_weekly)
                weekly_path.write_text(no_py_ver, encoding="utf-8")
                if extra_ctx is not None:
                    with extra_ctx, self.assertRaises(upgrade.UpgradeError) as with_ctx:
                        upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                else:
                    with self.assertRaises(upgrade.UpgradeError) as with_ctx:
                        upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertIn("python-version", str(with_ctx.exception))
                # Also verify `_find_workflow_structural_diffs` flags the missing `with:` key symmetrically.
                if extra_ctx is not None:
                    with extra_ctx:
                        with_sdiffs = upgrade._find_workflow_structural_diffs(no_py_ver, orig_weekly, builders_explicit=False)
                else:
                    with_sdiffs = upgrade._find_workflow_structural_diffs(no_py_ver, orig_weekly, builders_explicit=False)
                self.assertTrue(any("with" in d for d in with_sdiffs), with_sdiffs)
                if extra_ctx is not None:
                    with extra_ctx:
                        _, rep_with_code = upgrade.run_upgrade(
                            repo=repo, profile="recommended", replace_workflows=True, no_actionlint=True
                        )
                else:
                    _, rep_with_code = upgrade.run_upgrade(
                        repo=repo, profile="recommended", replace_workflows=True, no_actionlint=True
                    )
                self.assertEqual(rep_with_code, 0)
                self.assertEqual(weekly_path.read_text(encoding="utf-8"), orig_weekly)

                # Removing a scoped env var completely (both non-path `NEEDS_OWNER_LABEL` and
                # path/report `REVIEWER_VALUE_REPORT_PATH`) fails closed by default and succeeds
                # with --replace-workflows.
                for env_key in ("NEEDS_OWNER_LABEL", "REVIEWER_VALUE_REPORT_PATH"):
                    no_env_weekly = re.sub(
                        rf"(?m)^[ \t]+{re.escape(env_key)}:.*\n",
                        "",
                        orig_weekly,
                        count=1,
                    )
                    self.assertNotEqual(no_env_weekly, orig_weekly, env_key)
                    weekly_path.write_text(no_env_weekly, encoding="utf-8")
                    if extra_ctx is not None:
                        with extra_ctx, self.assertRaises(upgrade.UpgradeError, msg=env_key) as env_ctx:
                            upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                    else:
                        with self.assertRaises(upgrade.UpgradeError, msg=env_key) as env_ctx:
                            upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                    self.assertIn(env_key, str(env_ctx.exception))
                    if extra_ctx is not None:
                        with extra_ctx:
                            _, rep_env_code = upgrade.run_upgrade(
                                repo=repo, profile="recommended", replace_workflows=True, no_actionlint=True
                            )
                    else:
                        _, rep_env_code = upgrade.run_upgrade(
                            repo=repo, profile="recommended", replace_workflows=True, no_actionlint=True
                        )
                    self.assertEqual(rep_env_code, 0, env_key)
                    self.assertEqual(weekly_path.read_text(encoding="utf-8"), orig_weekly, env_key)

                # Removing a workflow-level `permissions:` block from weekly-status.yml fails
                # closed by default and succeeds with --replace-workflows.
                no_top_perm = orig_weekly.replace(
                    "permissions:\n  contents: read\n  issues: write\n  pull-requests: read\n",
                    "",
                    1,
                )
                self.assertNotEqual(no_top_perm, orig_weekly)
                weekly_path.write_text(no_top_perm, encoding="utf-8")
                if extra_ctx is not None:
                    with extra_ctx, self.assertRaises(upgrade.UpgradeError) as top_perm_ctx:
                        upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                else:
                    with self.assertRaises(upgrade.UpgradeError) as top_perm_ctx:
                        upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertIn("removed permissions: block in top-level", str(top_perm_ctx.exception))
                if extra_ctx is not None:
                    with extra_ctx:
                        _, rep_top_perm_code = upgrade.run_upgrade(
                            repo=repo, profile="recommended", replace_workflows=True, no_actionlint=True
                        )
                else:
                    _, rep_top_perm_code = upgrade.run_upgrade(
                        repo=repo, profile="recommended", replace_workflows=True, no_actionlint=True
                    )
                self.assertEqual(rep_top_perm_code, 0)
                self.assertEqual(weekly_path.read_text(encoding="utf-8"), orig_weekly)

                # Removing a job-level `permissions:` block from local-cli-audit.yml (e.g. to
                # inherit workflow-level permissions) fails closed by default and succeeds with
                # --replace-workflows.
                local_audit_path = repo / ".github/workflows/local-cli-audit.yml"
                orig_local_audit = local_audit_path.read_text(encoding="utf-8")
                no_job_perm = orig_local_audit.replace(
                    "    permissions:\n      contents: read\n      pull-requests: read\n",
                    "",
                    1,
                )
                self.assertNotEqual(no_job_perm, orig_local_audit)
                local_audit_path.write_text(no_job_perm, encoding="utf-8")
                if extra_ctx is not None:
                    with extra_ctx, self.assertRaises(upgrade.UpgradeError) as job_perm_ctx:
                        upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                else:
                    with self.assertRaises(upgrade.UpgradeError) as job_perm_ctx:
                        upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertIn("removed permissions: block in job:prepare", str(job_perm_ctx.exception))
                if extra_ctx is not None:
                    with extra_ctx:
                        _, rep_job_perm_code = upgrade.run_upgrade(
                            repo=repo, profile="recommended", replace_workflows=True, no_actionlint=True
                        )
                else:
                    _, rep_job_perm_code = upgrade.run_upgrade(
                        repo=repo, profile="recommended", replace_workflows=True, no_actionlint=True
                    )
                self.assertEqual(rep_job_perm_code, 0)
                self.assertEqual(local_audit_path.read_text(encoding="utf-8"), orig_local_audit)

    def test_upgrade_honors_configured_lane_runner_builders_changes_without_cli_flag(self) -> None:
        for mode_label, extra_ctx in (
            ("pyyaml", None),
            ("stdlib_no_yaml", patch.dict(sys.modules, {"yaml": None})),
        ):
            with self.subTest(mode=mode_label), tempfile.TemporaryDirectory() as tmp:
                cfg = config.load_config(EXAMPLE_CONFIG)
                cfg.setdefault("owner_surface", {})["lane_runner_builders"] = ["claude"]
                repo = _make_repo(Path(tmp), f"cfg_builders_{mode_label}", builders=("claude",), cfg_override=cfg)
                cfg_path = repo / "code-mower.yml"
                dispatch_path = repo / ".github/workflows/dispatch-lanes.yml"
                runner_path = repo / ".github/workflows/lane-mac-runner.yml"
                readme_path = repo / "docs/lanes/README.md"
                found_b, parsed_b = upgrade._extract_workflow_env_json(
                    dispatch_path.read_text(encoding="utf-8"), "CODE_MOWER_BUILDER_LANES_JSON"
                )
                self.assertTrue(found_b)
                self.assertEqual([item["lane"] for item in parsed_b], ["claude"])

                # Expanding owner_surface.lane_runner_builders in code-mower.yml (without passing
                # --builders) reconciles CODE_MOWER_BUILDER_LANES_JSON, dispatch inputs/matrix,
                # and docs/lanes/README.md cleanly.
                cfg["owner_surface"]["lane_runner_builders"] = ["claude", "codex"]
                cfg_path.write_text(_render_provider_catalog(cfg), encoding="utf-8")
                if extra_ctx is not None:
                    with extra_ctx:
                        add_res, add_code = upgrade.run_upgrade(
                            repo=repo,
                            profile="recommended",
                            replace_wrappers=True,
                            no_actionlint=True,
                        )
                else:
                    add_res, add_code = upgrade.run_upgrade(
                        repo=repo,
                        profile="recommended",
                        replace_wrappers=True,
                        no_actionlint=True,
                    )
                self.assertEqual((add_code, add_res["builders"]), (0, ["claude", "codex"]))
                found_add, parsed_add = upgrade._extract_workflow_env_json(
                    dispatch_path.read_text(encoding="utf-8"), "CODE_MOWER_BUILDER_LANES_JSON"
                )
                self.assertTrue(found_add)
                self.assertEqual([item["lane"] for item in parsed_add], ["claude", "codex"])
                runner_after_add = runner_path.read_text(encoding="utf-8")
                self.assertIn("Lane to run (claude, codex or all)", runner_after_add)
                self.assertIn('lane: ["claude", "codex"]', runner_after_add)
                self.assertIn("`lanes/codex.md`", readme_path.read_text(encoding="utf-8"))

                # Narrowing owner_surface.lane_runner_builders back to ["claude"] (without
                # --builders) also reconciles cleanly.
                cfg["owner_surface"]["lane_runner_builders"] = ["claude"]
                cfg_path.write_text(_render_provider_catalog(cfg), encoding="utf-8")
                if extra_ctx is not None:
                    with extra_ctx:
                        rm_res, rm_code = upgrade.run_upgrade(
                            repo=repo,
                            profile="recommended",
                            replace_wrappers=True,
                            no_actionlint=True,
                        )
                else:
                    rm_res, rm_code = upgrade.run_upgrade(
                        repo=repo,
                        profile="recommended",
                        replace_wrappers=True,
                        no_actionlint=True,
                    )
                self.assertEqual((rm_code, rm_res["builders"]), (0, ["claude"]))
                found_rm, parsed_rm = upgrade._extract_workflow_env_json(
                    dispatch_path.read_text(encoding="utf-8"), "CODE_MOWER_BUILDER_LANES_JSON"
                )
                self.assertTrue(found_rm)
                self.assertEqual([item["lane"] for item in parsed_rm], ["claude"])
                runner_after_rm = runner_path.read_text(encoding="utf-8")
                self.assertIn("Lane to run (claude or all)", runner_after_rm)
                self.assertIn('lane: ["claude"]', runner_after_rm)
                self.assertNotIn("`lanes/codex.md`", readme_path.read_text(encoding="utf-8"))

                # Non-builder customizations in dispatch-lanes.yml STILL fail closed even when
                # owner_surface.lane_runner_builders is configured.
                custom_dispatch = dispatch_path.read_text(encoding="utf-8").replace(
                    "      CODE_MOWER_BUILDER_LANES_JSON:",
                    '      CUSTOM_NON_BUILDER_ENV: "keep"\n      CODE_MOWER_BUILDER_LANES_JSON:',
                    1,
                )
                dispatch_path.write_text(custom_dispatch, encoding="utf-8")
                if extra_ctx is not None:
                    with extra_ctx, self.assertRaises(upgrade.UpgradeError) as nb_ctx:
                        upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                else:
                    with self.assertRaises(upgrade.UpgradeError) as nb_ctx:
                        upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertIn("CUSTOM_NON_BUILDER_ENV", str(nb_ctx.exception))

    def test_obsolete_stale_label_workflow_detected_when_profile_excludes_lane(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = config.load_config(EXAMPLE_CONFIG)
            cfg["profiles"]["claude_only"] = {
                "description": "Claude audit only",
                "lanes": ["claude_audit"],
            }
            cfg["lanes"]["codex"]["review_hygiene"]["workflow"] = ".github/workflows/codex-clear-stale.yml"
            # Also verify a custom-named review_hygiene.workflow on an inactive lane is discovered
            # from config, while an unrelated user *-clear-stale.yml without Code Mower markers is ignored.
            extra_lane = copy.deepcopy(cfg["lanes"]["codex"])
            extra_lane["labels"] = {
                "needs": "retired-extra-audit",
                "done": "retired-extra-audited",
                "blocked": "retired-extra-blocked",
            }
            extra_lane["review_hygiene"]["workflow"] = ".github/workflows/custom-stale-sweep.yml"
            cfg["lanes"]["retired_extra"] = extra_lane

            rec_repo = _make_repo(Path(tmp), "obs_stale_src", profile_id="recommended", cfg_override=cfg)
            repo = _make_repo(Path(tmp), "obs_stale_profile", profile_id="claude_only", cfg_override=cfg)
            codex_stale = repo / ".github/workflows/codex-clear-stale.yml"
            codex_labeler = repo / ".github/workflows/codex-audit-labeler.yml"
            shutil.copy2(rec_repo / ".github/workflows/codex-clear-stale.yml", codex_stale)
            shutil.copy2(rec_repo / ".github/workflows/codex-audit-labeler.yml", codex_labeler)

            custom_stale = repo / ".github/workflows/custom-stale-sweep.yml"
            custom_stale.write_text(codex_stale.read_text(encoding="utf-8"), encoding="utf-8")
            user_stale = repo / ".github/workflows/my-clear-stale.yml"
            user_stale.write_text(
                "name: User Clear Stale\non: workflow_dispatch\njobs:\n  run:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n",
                encoding="utf-8",
            )

            sw_res, sw_code = upgrade.run_upgrade(
                repo=repo,
                profile="claude_only",
                no_actionlint=True,
            )
            self.assertEqual(sw_code, 0)
            expected_obsolete = [
                ".github/workflows/codex-audit-labeler.yml",
                ".github/workflows/codex-clear-stale.yml",
                ".github/workflows/custom-stale-sweep.yml",
            ]
            self.assertEqual(sw_res["obsolete_managed_workflows"], expected_obsolete)
            # Never auto-deleted.
            self.assertTrue(codex_stale.is_file())
            self.assertTrue(codex_labeler.is_file())
            self.assertTrue(custom_stale.is_file())
            self.assertTrue(user_stale.is_file())

            chk_res, chk_code = upgrade.run_upgrade(
                repo=repo,
                profile="claude_only",
                check=True,
                no_actionlint=True,
            )
            self.assertEqual(
                (chk_code, chk_res["status"], chk_res["obsolete_managed_workflows"]),
                (upgrade.EXIT_DRIFT, "drift", expected_obsolete),
            )

            for p in (codex_stale, codex_labeler, custom_stale):
                p.unlink()
            clean_res, clean_code = upgrade.run_upgrade(
                repo=repo,
                profile="claude_only",
                check=True,
                no_actionlint=True,
            )
            self.assertEqual(
                (clean_code, clean_res["status"], clean_res["obsolete_managed_workflows"]),
                (0, "ok", []),
            )

    def test_yaml_loaders_fallback_from_libyaml_on_empty_flow_map_values(self) -> None:
        yaml_mod = upgrade._load_yaml_module()
        self.assertIsNotNone(yaml_mod)
        text = (
            "name: flow-compat\n"
            "on: {push:, pull_request:}\n"
            "jobs:\n"
            "  audit:\n"
            "    runs-on: {labels: [self-hosted, custom-linux]}\n"
            "    env:\n"
            "      MODE: fast\n"
        )
        safe_parsed = upgrade._safe_load_yaml(yaml_mod, text)
        base_parsed = upgrade._base_load_yaml(yaml_mod, text)
        self.assertEqual(safe_parsed["jobs"]["audit"]["runs-on"]["labels"], ["self-hosted", "custom-linux"])
        self.assertEqual(base_parsed["jobs"]["audit"]["env"]["MODE"], "fast")


    def _run_upgrade_cli(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            return upgrade.main(list(args)), out.getvalue()

    def test_missing_config_error_hints_pin_only_and_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "no_cfg"
            repo.mkdir(parents=True)
            with self.assertRaises(upgrade.UpgradeError) as ctx:
                upgrade.run_upgrade(repo=repo, no_actionlint=True)
            rc, raw = self._run_upgrade_cli("--repo", str(repo), "--json")
            payload = json.loads(raw)
            self.assertTrue("--pin-only" in str(ctx.exception) and "code-mower init" in str(ctx.exception) and (rc, payload["status"]) == (upgrade.EXIT_ERROR, "error") and "--pin-only" in payload["error"])

    def test_pin_only_managed_files_and_readonly_workflow_advisories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "pin_only_repo"
            (repo / "tools").mkdir(parents=True)
            (repo / ".github" / "workflows").mkdir(parents=True)
            (repo / ".gitignore").write_text(".code-mower/\n", encoding="utf-8")
            pin_file, wf = repo / "tools" / "code_mower_standalone_pin.env", repo / ".github" / "workflows" / "custom.yml"
            orig_pin = '# Header\nCODE_MOWER_STANDALONE_REPO_URL="https://github.com/example/code-mower.git"\nCODE_MOWER_STANDALONE_REF="v1.7.0" # keep\nCODE_MOWER_STANDALONE_EXTRA="keep"\n'
            orig_wf = "name: Custom\non: push\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - run: |\n          # pip install code-mower==1.7.0\n          pip install code-mower==1.7.0\n          pip install code-mower==1.8\n          pip install code-mower==v1.8.0\n          pip install code-mower==1.8.0 # old code-mower==1.7.0\n          pip install 'code-mower==1.7.0+secret'\n          pip install my-code-mower==1.7.0\n          pip install 'code-mower==1.7.0,<1.8.0' code-mower==1.7.${{ inputs.patch }} code-mower==1.7.$PATCH\n          curl -fsSL https://example.com/code-mower==1.7.0.whl\n"
            pin_file.write_text(orig_pin, encoding="utf-8")
            wf.write_text(orig_wf, encoding="utf-8")
            for kwargs in ({"pin_only": True}, {"pin": "../bad", "pin_only": True}, {"pin": "v1.8.0", "pin_only": True, "profile": "recommended"}, {"pin": "v1.8.0", "pin_only": True, "replace_workflows": True}):
                with self.assertRaises(upgrade.UpgradeError):
                    upgrade.run_upgrade(repo=repo, no_actionlint=True, **kwargs)
            chk_r, chk_c = upgrade.run_upgrade(repo=repo, pin="v1.8.0", pin_only=True, check=True, no_actionlint=True)
            self.assertEqual((chk_c, chk_r["status"], chk_r["pin_only"], chk_r["package_version"], chk_r["summary"]["created"], chk_r["summary"]["updated"]), (upgrade.EXIT_DRIFT, "drift", True, "1.8.0", 1, 1))
            adv_reason = "advisory: literal code-mower pin in custom workflow (not auto-edited by --pin-only)"
            self.assertEqual(chk_r["manual_review"], [{"path": ".github/workflows/custom.yml", "line": 9, "found_version": "1.7.0", "target_version": "1.8.0", "advisory": True, "reason": adv_reason}, {"path": ".github/workflows/custom.yml", "line": 13, "found_version": "<redacted>", "target_version": "1.8.0", "advisory": True, "reason": adv_reason}])
            self.assertTrue("secret" not in json.dumps(chk_r) and "Custom workflows are never modified" in chk_r["scope_note"] and chk_r["validation"]["agent_rules_ignored_by_gitignore"])
            dry_r, dry_c = upgrade.run_upgrade(repo=repo, pin="v1.8.0", pin_only=True, dry_run=True, no_actionlint=True)
            self.assertTrue((dry_c, pin_file.read_text(encoding="utf-8"), wf.read_text(encoding="utf-8")) == (upgrade.EXIT_OK, orig_pin, orig_wf) and not (repo / ".code-mower" / "AGENT_RULES.md").exists() and "Advisory manual review hints (2):" in upgrade.render_upgrade_text(dry_r))
            app_r, app_c = upgrade.run_upgrade(repo=repo, pin="v1.8.0", pin_only=True, no_actionlint=True)
            self.assertEqual((app_c, app_r["status"], wf.read_text(encoding="utf-8")), (upgrade.EXIT_OK, "ok", orig_wf))
            self.assertTrue('CODE_MOWER_STANDALONE_REF="v1.8.0" # keep' in (pin_txt := pin_file.read_text(encoding="utf-8")) and 'CODE_MOWER_STANDALONE_EXTRA="keep"' in pin_txt and (repo / ".code-mower" / "AGENT_RULES.md").is_file())
            rc, raw = self._run_upgrade_cli("--repo", str(repo), "--pin", "v1.8.0", "--pin-only", "--check", "--json", "--no-actionlint")
            payload = json.loads(raw)
            self.assertTrue((rc, payload["status"], len(payload["manual_review"]), payload["summary"]["preserved"]) == (upgrade.EXIT_OK, "ok", 2, 1) and any(f["path"] == ".github/workflows/custom.yml" and f["status"] == "preserved" for f in payload["files"]) and all(item["advisory"] is True for item in payload["manual_review"]) and "Note: `--pin-only` updates only" in (txt := upgrade.render_upgrade_text(payload)) and "managed pin-only files are up to date" in txt)
            rules_file = repo / ".code-mower" / "AGENT_RULES.md"
            custom_rules = rules_file.read_text(encoding="utf-8") + "\n## Repo-Specific Customizations\n- Keep custom note.\n"
            rules_file.write_text(custom_rules, encoding="utf-8")
            pres_r, pres_c = upgrade.run_upgrade(repo=repo, pin="v1.8.0", builders="claude", pin_only=True, no_actionlint=True)
            self.assertTrue(pres_c == upgrade.EXIT_OK and rules_file.read_text(encoding="utf-8") == custom_rules and any(f["path"] == ".code-mower/AGENT_RULES.md" and f["status"] == "preserved" for f in pres_r["files"]) and any("--force" in w for w in pres_r["warnings"]))
            frc_r, frc_c = upgrade.run_upgrade(repo=repo, pin="v1.8.0", builders="claude", pin_only=True, force=True, no_actionlint=True)
            self.assertTrue((frc_c, frc_r["summary"]["updated"]) == (upgrade.EXIT_OK, 1) and "## Repo-Specific Customizations" not in rules_file.read_text(encoding="utf-8"))
            from code_mower import agent_rules as cm_agent_rules
            orig_render = cm_agent_rules.render_agent_rules_markdown
            with patch.object(cm_agent_rules, "render_agent_rules_markdown", side_effect=lambda **kw: orig_render(**kw) + "\n## New Canonical v1.9 Section\n"):
                hist_r, hist_c = upgrade.run_upgrade(repo=repo, pin="v1.9.0", builders="claude", pin_only=True, no_actionlint=True)
            self.assertTrue((hist_c, hist_r["summary"]["updated"]) == (upgrade.EXIT_OK, 2) and "## New Canonical v1.9 Section" in rules_file.read_text(encoding="utf-8"))
            rules_file.write_text("- **Policy profile:** `regulated`\n- **PR size target:** `<= 400` changed lines per PR\n- **Configured builders:** claude and codex (secret-BAD-meta)\n", encoding="utf-8")
            pin_file.write_bytes(b'CODE_MOWER_STANDALONE_REF="v1.7.0"\n')
            co_r, co_c = upgrade.run_upgrade(repo=repo, pin="v1.8.0", builders="codex", pin_only=True, no_actionlint=True)
            self.assertTrue((co_c, co_r["summary"]["updated"], pin_file.read_bytes()) == (upgrade.EXIT_OK, 1, b'CODE_MOWER_STANDALONE_REF="v1.8.0"\n') and "secret-BAD-meta" not in json.dumps(co_r) and any(f["path"] == ".code-mower/AGENT_RULES.md" and f["status"] == "preserved" for f in co_r["files"]))
            rep_r, rep_c = upgrade.run_upgrade(repo=repo, pin="v1.8.0", builders="codex", pin_only=True, force=True, no_actionlint=True)
            rep_txt = rules_file.read_text(encoding="utf-8")
            self.assertTrue((rep_c, rep_r["builders"]) == (upgrade.EXIT_OK, ["codex"]) and "- **Policy profile:** `regulated`" in rep_txt and "- **PR size target:** `<= 400`" in rep_txt and "- **Configured builders:** `codex`" in rep_txt)
            for raw_in, target_pin, expected_out, check_pres in (
                (b'CODE_MOWER_STANDALONE_REF="v1.8.0"\r\n', "v1.8.0", b'CODE_MOWER_STANDALONE_REF="v1.8.0"\n', False),
                (b'CODE_MOWER_STANDALONE_EXTRA="keep"\r\n', "v1.8.0", b'CODE_MOWER_STANDALONE_EXTRA="keep"\nCODE_MOWER_STANDALONE_REF="v1.8.0"\n', False),
                (b'CODE_MOWER_STANDALONE_REF="v1.7.0" # old rationale\nOTHER=";"\nlower_var=ok\nexport lower_var\nESC="dir\\\\" # keep\nHASH=foo\\ #bar\nTRAIL=foo\\ \nEMPTY= # ok\nCODE_MOWER_STANDALONE_SOURCE_DIR="/opt/cache;code-mower (v1)"\n  CODE_MOWER_STANDALONE_REF=#placeholder\n', "v1.9.0", b'# old rationale\nOTHER=";"\nlower_var=ok\nexport lower_var\nESC="dir\\\\" # keep\nHASH=foo\\ #bar\nTRAIL=foo\\ \nEMPTY= # ok\nCODE_MOWER_STANDALONE_SOURCE_DIR="/opt/cache;code-mower (v1)"\nCODE_MOWER_STANDALONE_REF="v1.9.0"\n', True),
                (b"CODE_MOWER_STANDALONE_REF='v1.7.0'\nexport CODE_MOWER_STANDALONE_REF=\"v1.7.0\"\nexport CODE_MOWER_STANDALONE_REF # scope=children\n", "v1.8.0", b'CODE_MOWER_STANDALONE_REF="v1.8.0"\nexport CODE_MOWER_STANDALONE_REF # scope=children\n', False),
            ):
                pin_file.write_bytes(raw_in)
                self.assertEqual(upgrade.run_upgrade(repo=repo, pin=target_pin, builders="codex", pin_only=True, check=True, no_actionlint=True)[1], upgrade.EXIT_DRIFT)
                up_r, up_c = upgrade.run_upgrade(repo=repo, pin=target_pin, builders="codex", pin_only=True, no_actionlint=True)
                self.assertTrue((up_c, up_r["summary"]["updated"], pin_file.read_bytes()) == (upgrade.EXIT_OK, 1, expected_out) and (not check_pres or "standalone_pin" in up_r["preserved_customizations"]))
            self.assertEqual(upgrade.run_upgrade(repo=repo, pin="v1.8.0", builders="codex", pin_only=True, check=True, no_actionlint=True)[1], upgrade.EXIT_OK)
            with patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
                unr_r, unr_c = upgrade.run_upgrade(repo=repo, pin="v1.8.0", builders="codex", pin_only=True, check=True, no_actionlint=True)
            self.assertTrue(unr_c == upgrade.EXIT_OK and any("unreadable directory" in w for w in unr_r["warnings"]))
            for bad_pin in (b'# comment\rCODE_MOWER_STANDALONE_REPO=other/repo\nCODE_MOWER_STANDALONE_REF="v1.7.0"\n', b'CODE_MOWER_STANDALONE_REF="v1.7.0" # inline\rOTHER=1\n', b'CODE_MOWER_STANDALONE_REF="v1.7.0"\rCODE_MOWER_STANDALONE_EXTRA="keep"', 'CODE_MOWER_STANDALONE_REF="v1.7.0"\u2028CODE_MOWER_STANDALONE_EXTRA="x"\n'.encode(), b'echo foo=bar\nCODE_MOWER_STANDALONE_REF="v1.7.0"\n', b'KEY =val\nCODE_MOWER_STANDALONE_REF="v1.7.0"\n', b'OTHER= false\nCODE_MOWER_STANDALONE_REF="v1.7.0"\n', b'ARR=(\nCODE_MOWER_STANDALONE_REF="v1.7.0"\n)\n', b"cat <<'EOF'\nCODE_MOWER_STANDALONE_REF=\"v1.7.0\"\nEOF\n", b'MSG="hello\nCODE_MOWER_STANDALONE_REF="v1.7.0"\nworld"\n', b'FOO=bar \\\nCODE_MOWER_STANDALONE_REF="v1.7.0"\n'):
                pin_file.write_bytes(bad_pin)
                with self.assertRaises(upgrade.UpgradeError):
                    upgrade.run_upgrade(repo=repo, pin="v1.8.0", builders="codex", pin_only=True, check=True, no_actionlint=True)

    def test_pin_only_prerelease_sha_custom_config_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "pin_only_variants"
            (repo / ".github" / "workflows").mkdir(parents=True)
            wf, orig_wf = repo / ".github" / "workflows" / "ci.yml", "name: CI\non: push\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - run: pip install code-mower==1.8.0rc1\n      - run: pip install code-mower==1.7.0\n"
            wf.write_text(orig_wf, encoding="utf-8")
            pre_r, pre_c = upgrade.run_upgrade(repo=repo, pin="v1.8.0-rc.1", pin_only=True, no_actionlint=True)
            self.assertTrue((pre_c, pre_r["package_version"], pre_r["summary"]["skipped"]) == (upgrade.EXIT_OK, "1.8.0rc1", 1) and [(m["line"], m["found_version"], m["target_version"]) for m in pre_r["manual_review"]] == [(8, "1.7.0", "1.8.0rc1")] and wf.read_text(encoding="utf-8") == orig_wf)
            for non_rel in ("0123456789abcdef0123456789abcdef01234567", "1.8.0"):
                sha_r, sha_c = upgrade.run_upgrade(repo=repo, pin=non_rel, pin_only=True, check=True, no_actionlint=True)
                self.assertTrue((sha_c, sha_r["package_version"], sha_r["manual_review"]) == (upgrade.EXIT_OK, None, []) and any("not mapped to PyPI versions" in w for w in sha_r["warnings"]) and any(f["path"] == ".github/workflows/ci.yml" and f["status"] == "preserved" for f in sha_r["files"]))
            (repo / "code-mower.yml").mkdir()
            custom_cfg, cwd_dir = repo / "custom-config.yml", Path(tmp) / "other_cwd"
            cwd_dir.mkdir()
            (cwd_dir / "cwd-only.yml").write_text("audit:\n  policy_profile: solo\n", encoding="utf-8")
            orig_cwd = Path.cwd()
            try:
                os.chdir(cwd_dir)
                with self.assertRaises(upgrade.UpgradeError):
                    upgrade.run_upgrade(repo=repo, config="cwd-only.yml", pin="v1.8.0", pin_only=True, check=True, no_actionlint=True)
                self.assertEqual(upgrade.run_upgrade(repo=repo, config=str(cwd_dir / "cwd-only.yml"), pin="v1.8.0", pin_only=True, check=True, no_actionlint=True)[1], upgrade.EXIT_DRIFT)
            finally:
                os.chdir(orig_cwd)
            custom_cfg.write_text("audit:\n  policy_profile: regulated\nowner_surface:\n  lane_runner_builders:\n    - claude\n    - codex\n", encoding="utf-8")
            cfg_r, cfg_c = upgrade.run_upgrade(repo=repo, config="custom-config.yml", pin="v1.8.0", pin_only=True, no_actionlint=True)
            rules_path = repo / ".code-mower" / "AGENT_RULES.md"
            self.assertTrue((cfg_c, cfg_r["builders"]) == (upgrade.EXIT_OK, ["claude", "codex"]) and "- **Policy profile:** `regulated`" in rules_path.read_text(encoding="utf-8"))
            with self.assertRaises(upgrade.UpgradeError) as conf_ctx:
                upgrade.run_upgrade(repo=repo, config="custom-config.yml", builders="claude", pin="v1.8.0", pin_only=True, check=True, no_actionlint=True)
            self.assertIn("custom-config.yml", str(conf_ctx.exception))
            disp_wf, disp_yaml, mac_wf, mac_sh = repo / ".github" / "workflows" / "dispatch-lanes.yml", repo / ".github" / "workflows" / "dispatch-lanes.yaml", repo / ".github" / "workflows" / "lane-mac-runner.yml", repo / "tools" / "lanes" / "run_mac_lane.sh"
            mac_sh.parent.mkdir(parents=True, exist_ok=True)
            for prep, exp_b in (
                (lambda: mac_sh.write_text("#!/bin/sh\necho ok\n", encoding="utf-8"), ["claude", "codex"]),
                (lambda: (mac_sh.unlink(), disp_wf.write_text("# comment CODE_MOWER_BUILDER_LANES_JSON\nname: C\non: workflow_dispatch\n", encoding="utf-8"), disp_yaml.write_text("name: D\non: workflow_dispatch\nenv:\n  CODE_MOWER_BUILDER_LANES_JSON: '[]'\n", encoding="utf-8")), []),
                (lambda: (disp_yaml.unlink(), disp_wf.write_text('name: D\non: workflow_dispatch\nenv:\n  CODE_MOWER_BUILDER_LANES_JSON: \'[{"lane": "cursor"}]\'\n', encoding="utf-8")), ["cursor"]),
                (lambda: (rules_path.unlink(missing_ok=True), disp_wf.write_text("# tools/lanes/run_mac_lane.sh lane_configs/\nname: C\non: workflow_dispatch\njobs:\n  d:\n    runs-on: ubuntu-latest\n    steps:\n      - run: pip install code-mower==1.7.0\n", encoding="utf-8"), mac_wf.write_text("# tools/lanes/run_mac_lane.sh\nname: C\non: workflow_dispatch\njobs:\n  d:\n    runs-on: ubuntu-latest\n    steps:\n      - run: |\n          # tools/lanes/run_mac_lane.sh\n          cat lane_configs/prod.yml\n", encoding="utf-8")), []),
                (lambda: [p.write_text("# CODE_MOWER_BUILDER_LANES_JSON\nname: BadScalar\non: workflow_dispatch\nenv:\n  BAD: 0x_\njobs:\n  d:\n    runs-on: ubuntu-latest\n    steps:\n      - run: cat lane_configs/prod.yml\n", encoding="utf-8") for p in (disp_wf, mac_wf)], []),
            ):
                prep()
                r_b, c_b = upgrade.run_upgrade(repo=repo, config=str(cwd_dir / "cwd-only.yml"), pin="v1.8.0", pin_only=True, check=True, no_actionlint=True)
                self.assertEqual((c_b, r_b["builders"]), (upgrade.EXIT_DRIFT, exp_b))
            mac_wf.unlink()
            for setup_fn, extra_args, exp_token, secret in (
                (lambda: custom_cfg.write_text("audit:\n  policy_profile: secret-invalid-profile\n", encoding="utf-8"), ["--config", "custom-config.yml"], "audit.policy_profile", "secret-invalid-profile"),
                (lambda: custom_cfg.write_text('owner_surface:\n  lane_runner_builders:\n    - "secret-BAD-lane!"\n', encoding="utf-8"), ["--config", "custom-config.yml"], "owner_surface.lane_runner_builders", "secret-BAD-lane!"),
                (lambda: custom_cfg.write_text("owner_surface:\n  lane_runner_builders:\n    - true\n", encoding="utf-8"), ["--config", "custom-config.yml"], "owner_surface.lane_runner_builders", "True"),
                (lambda: custom_cfg.write_text("owner_surface: {}\n", encoding="utf-8"), ["--config", "custom-config.yml", "--builders", "secret-BAD-cli!"], "--builders", "secret-BAD-cli!"),
                (lambda: (rules_path.unlink(missing_ok=True), disp_wf.write_text('name: D\non: workflow_dispatch\nenv:\n  CODE_MOWER_BUILDER_LANES_JSON: \'[{"lane": "secret-BAD-disp!"}]\'\njobs:\n  d:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n', encoding="utf-8")), ["--config", "custom-config.yml"], "CODE_MOWER_BUILDER_LANES_JSON", "secret-BAD-disp!"),
                (lambda: (rules_path.unlink(missing_ok=True), disp_wf.write_text(f"name: D\non: workflow_dispatch\nenv:\n  CODE_MOWER_BUILDER_LANES_JSON: '[{ '9' * 5000 }]'\njobs:\n  d:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n", encoding="utf-8")), ["--config", "custom-config.yml"], "dispatch-lanes.yml", "9" * 100),
                (lambda: (rules_path.unlink(missing_ok=True), disp_wf.write_text("env:\n  CODE_MOWER_BUILDER_LANES_JSON: '" + "[" * 2000 + "]" * 2000 + "'\n", encoding="utf-8")), ["--config", "custom-config.yml"], "dispatch-lanes.yml", "RecursionError"),
                (lambda: (disp_wf.unlink(missing_ok=True), rules_path.unlink(missing_ok=True), (repo / "tools").mkdir(exist_ok=True), (repo / "tools" / "code_mower_standalone_pin.env").write_text('CODE_MOWER_STANDALONE_REF="secret;bad-pin!"\n', encoding="utf-8")), ["--config", "custom-config.yml"], "CODE_MOWER_STANDALONE_REF", "secret;bad-pin!"),
            ):
                setup_fn()
                erc, val = self._run_upgrade_cli("--repo", str(repo), "--pin", "v1.8.0", "--pin-only", "--check", "--json", "--no-actionlint", *extra_args)
                self.assertTrue(erc == upgrade.EXIT_ERROR and exp_token in val and secret not in val and (exp_token != "dispatch-lanes.yml" or "--builders" in val), msg=exp_token)
            with self.assertRaises(upgrade.UpgradeError) as int_ctx:
                upgrade._detect_builders(repo, {"owner_surface": {"lane_runner_builders": [123]}}, None, init, config_label="custom-config.yml")
            self.assertTrue("owner_surface.lane_runner_builders" in str(int_ctx.exception) and "123" not in str(int_ctx.exception))
            sym_repo, ext_wf, ext_dir = Path(tmp) / "pin_only_symlink_wf", Path(tmp) / "external.yml", Path(tmp) / "ext_wfs"
            sym_wfs = sym_repo / ".github" / "workflows"
            sym_wfs.mkdir(parents=True)
            ext_wf.write_text("name: Ext\non: push\n", encoding="utf-8")
            for prep in (lambda: (sym_wfs / "fix-round-dispatch.yml").symlink_to(ext_wf), lambda: (shutil.rmtree(sym_wfs), ext_dir.mkdir(), sym_wfs.symlink_to(ext_dir))):
                prep()
                self.assertEqual(upgrade.run_upgrade(repo=sym_repo, pin="v1.8.0", pin_only=True, check=True, no_actionlint=True)[1], upgrade.EXIT_DRIFT)
            (repo / "tools" / "code_mower_standalone_pin.env").unlink(missing_ok=True)
            huge_wf = f"name: HugeVer\non: push\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - run: pip install code-mower=={'9' * 5000}\n      - run: pip install code-mower==1{'.1' * 5000}x\n      - run: echo {'code-mower[' * 8000}\n"
            wf.write_text(huge_wf, encoding="utf-8")
            import time
            t0, adv = time.monotonic(), upgrade._scan_workflow_pin_advisories(huge_wf, "1.8.0", rel_path=".github/workflows/ci.yml")
            hrc, hval = self._run_upgrade_cli("--repo", str(repo), "--config", "custom-config.yml", "--pin", "v1.8.0", "--pin-only", "--check", "--json", "--no-actionlint", "--builders", "claude")
            self.assertTrue((time.monotonic() - t0) < 2.0 and [m["found_version"] for m in adv] == ["<redacted>", "<redacted>"] and hrc == upgrade.EXIT_DRIFT and [m["found_version"] for m in json.loads(hval)["manual_review"]] == ["<redacted>", "<redacted>"])

    def test_upgrade_bot_authors_human_owner_check_warnings_and_offline_safety(self) -> None:
        from code_mower.doctor_checks import common as doctor_common
        from code_mower.doctor_checks import github_trusted_authors as doctor_trusted_authors

        # Remote parsing extracts (host, slug) for github.com + GHE and safely rejects malformed/non-host URLs.
        for remote_url, expected in (
            ("https://github.com/owner/repo.git", ("github.com", "owner/repo")),
            ("git@ghe.example.com:Org/Repo.git", ("ghe.example.com", "Org/Repo")),
            ("ssh://git@ghe.example.com:22/owner/repo.git", ("ghe.example.com", "owner/repo")),
            ("https://ghe.example.com:8443/owner/repo.git", ("", "")),
            ("https://github.com:notaport/owner/repo.git", ("", "")),
            ("https://[::1/owner/repo.git", ("", "")),
            ("https://github.com/org/sub/repo.git", ("", "")),
            ("/local/path/repo.git", ("", "")),
        ):
            self.assertEqual(upgrade._parse_github_remote(remote_url), expected, remote_url)

        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            # Offline / no-gh / no-git-remote / unreadable git config all skip silently without failing upgrade.
            with patch.object(upgrade.shutil, "which", return_value=None):
                self.assertEqual(upgrade._check_upgrade_bot_authors(repo, {}), [])
            with patch.object(upgrade.shutil, "which", return_value="/usr/bin/gh"):
                self.assertEqual(upgrade._check_upgrade_bot_authors(repo, {}), [])
            bad_git_repo = Path(tmp) / "bad_git_remote"
            (bad_git_repo / ".git").mkdir(parents=True)
            with patch.object(upgrade.subprocess, "run", return_value=upgrade.subprocess.CompletedProcess(["git"], 0, b"https://github.com/\xff/repo.git", b"")):
                self.assertEqual(upgrade._resolve_github_remote(bad_git_repo), ("", ""))
            with patch.object(upgrade.subprocess, "run", side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")):
                self.assertEqual(upgrade._resolve_github_remote(bad_git_repo), ("", ""))
            with patch.object(upgrade.shutil, "which", return_value="/usr/bin/gh"), \
                    patch.object(upgrade, "_resolve_github_remote", return_value=("github.com", "owner/repo")), \
                    patch.object(upgrade, "_gh_api_json_for_host", return_value=(None, {"error_type": "TimeoutExpired"})):
                self.assertEqual(upgrade._check_upgrade_bot_authors(repo, {}), [])

            fail_check = doctor_common.DoctorCheck(
                name="github.trusted_authors.human_owner",
                status=doctor_common.STATUS_FAIL,
                message="owner/repo lists a human repository owner login in CLAUDE_AUDIT_BOT_AUTHORS, CODEX_BOT_AUTHORS",
                detail={"repo": "owner/repo", "conflicting_variables": ["CLAUDE_AUDIT_BOT_AUTHORS", "CODEX_BOT_AUTHORS"]},
                remediation="Remove the human owner login.",
            )
            warn_check = doctor_common.DoctorCheck(
                name="github.trusted_authors.human_owner",
                status=doctor_common.STATUS_WARN,
                message="owner/repo could not inspect CLAUDE_AUDIT_BOT_AUTHORS to verify human owner exclusion",
                detail={"repo": "owner/repo", "unreadable_variables": ["CLAUDE_AUDIT_BOT_AUTHORS"]},
                remediation="Verify `gh auth` can read repository Actions variables.",
            )
            pass_check = doctor_common.DoctorCheck(
                name="github.trusted_authors.human_owner",
                status=doctor_common.STATUS_PASS,
                message="owner/repo bot author variables do not include a human owner login",
                detail={"repo": "owner/repo", "conflicting_variables": []},
            )

            # Untrusted non-github.com origin hosts are skipped with ZERO subprocess calls when GH_HOST does not match.
            for gh_env in ({}, {"GH_HOST": "other.ghe.internal"}):
                with patch.dict(os.environ, gh_env, clear=True), \
                        patch.object(upgrade.shutil, "which", return_value="/usr/bin/gh"), \
                        patch.object(upgrade, "_resolve_github_remote", return_value=("evil.example.com", "owner/repo")), \
                        patch.object(upgrade.subprocess, "run") as run_mock:
                    self.assertEqual(upgrade._check_upgrade_bot_authors(repo, {}), [])
                    run_mock.assert_not_called()

            # Standard + --pin-only upgrade pass GH_HOST only in each subprocess env (never mutating os.environ),
            # preserve remaining trusted reviewer accounts, fall back to github-actions[bot] when only human owner
            # was listed, and format host-qualified --repo <host>/<owner>/<repo> commands.
            seen_subprocess_hosts: list[str | None] = []
            def _fake_subprocess_run(cmd: list[str], *, env: dict[str, str] | None = None, **_kw):
                self.assertEqual(os.environ.get("GH_HOST"), "other.ghe.internal")
                seen_subprocess_hosts.append((env or {}).get("GH_HOST"))
                endpoint = cmd[2]
                if endpoint == "repos/owner/repo":
                    body = json.dumps({"owner": {"type": "User", "login": "owner"}}).encode()
                    return upgrade.subprocess.CompletedProcess(cmd, 0, body, b"")
                if endpoint.endswith("/CLAUDE_AUDIT_BOT_AUTHORS"):
                    return upgrade.subprocess.CompletedProcess(cmd, 0, json.dumps({"value": "owner"}).encode(), b"")
                if endpoint.endswith("/CODEX_BOT_AUTHORS"):
                    return upgrade.subprocess.CompletedProcess(cmd, 0, json.dumps({"value": "owner,codex-audit-bot[bot]"}).encode(), b"")
                return upgrade.subprocess.CompletedProcess(cmd, 1, b"", b"gh: Not Found (HTTP 404)")

            with patch.dict(os.environ, {"GH_HOST": "other.ghe.internal"}, clear=False), \
                    patch.object(upgrade.shutil, "which", return_value="/usr/bin/gh"), \
                    patch.object(upgrade, "_resolve_github_remote", return_value=("github.com", "owner/repo")), \
                    patch.object(upgrade.subprocess, "run", side_effect=_fake_subprocess_run):
                rep, code = upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True)
                self.assertEqual(os.environ.get("GH_HOST"), "other.ghe.internal")
                self.assertTrue(seen_subprocess_hosts and all(h == "github.com" for h in seen_subprocess_hosts))
                self.assertEqual(code, upgrade.EXIT_OK)
                self.assertEqual(len(rep["warnings"]), 1)
                warn_text = rep["warnings"][0]
                self.assertIn('gh variable set CLAUDE_AUDIT_BOT_AUTHORS --repo github.com/owner/repo --body "github-actions[bot]"', warn_text)
                self.assertIn('gh variable set CODEX_BOT_AUTHORS --repo github.com/owner/repo --body "codex-audit-bot[bot]"', warn_text)
                rendered = upgrade.render_upgrade_text(rep)
                self.assertIn("Warnings (1):", rendered)
                self.assertIn('gh variable set CODEX_BOT_AUTHORS --repo github.com/owner/repo --body "codex-audit-bot[bot]"', rendered)

                pin_rep, pin_code = upgrade.run_upgrade(repo=repo, pin="v1.11.2", pin_only=True, check=True, no_actionlint=True)
                self.assertIn(pin_code, (upgrade.EXIT_OK, upgrade.EXIT_DRIFT))
                self.assertTrue(any("github.com/owner/repo" in w and "codex-audit-bot[bot]" in w for w in pin_rep["warnings"]))

            # GHE hosts run when GH_HOST explicitly matches; org-inherited variables direct operators to GitHub
            # organization settings instead of `gh variable set --org` so existing variable visibility is preserved.
            org_fail = doctor_common.DoctorCheck(
                name="github.trusted_authors.human_owner",
                status=doctor_common.STATUS_FAIL,
                message="acme/repo lists a human repository owner login in CLAUDE_AUDIT_BOT_AUTHORS, CODEX_BOT_AUTHORS",
                detail={"repo": "acme/repo", "conflicting_variables": ["CLAUDE_AUDIT_BOT_AUTHORS", "CODEX_BOT_AUTHORS"]},
                remediation="Remove the human owner login.",
            )
            def _fake_org_gh_api(_gh_path: str, endpoint: str, *, host: str, http_timeout: int, doctor_github_api):
                self.assertEqual(host, "ghe.example.com")
                if endpoint == "repos/acme/repo":
                    return {"owner": {"type": "Organization", "login": "acme"}}, {}
                if endpoint.endswith("/CLAUDE_AUDIT_BOT_AUTHORS"):
                    return {"value": "org-human,claude-audit-bot[bot]"}, {}
                if endpoint.startswith("repos/acme/repo/actions/organization-variables"):
                    return {"total_count": 2, "variables": [
                        {"name": "CODEX_BOT_AUTHORS", "value": "org-human,codex-audit-bot[bot]"},
                        {"name": "CODE_MOWER_OWNER_LOGIN", "value": "org-human"},
                    ]}, {}
                return None, {"http_status": 404}
            with patch.dict(os.environ, {"GH_HOST": "ghe.example.com"}, clear=False), \
                    patch.object(upgrade.shutil, "which", return_value="/usr/bin/gh"), \
                    patch.object(upgrade, "_resolve_github_remote", return_value=("ghe.example.com", "acme/repo")), \
                    patch.object(upgrade, "_gh_api_json_for_host", side_effect=_fake_org_gh_api):
                org_warnings = upgrade._check_upgrade_bot_authors(repo, {})
                self.assertEqual(len(org_warnings), 1)
                self.assertIn('gh variable set CLAUDE_AUDIT_BOT_AUTHORS --repo ghe.example.com/acme/repo --body "claude-audit-bot[bot]"', org_warnings[0])
                self.assertIn("check which repositories inherit organization Actions variable CODEX_BOT_AUTHORS in ghe.example.com/acme", org_warnings[0])
                self.assertIn("verify each listed account's role across them before editing the shared value", org_warnings[0])
                self.assertIn("preserving existing visibility", org_warnings[0])
                self.assertIn('if only ghe.example.com/acme/repo needs a narrower list, set a repository-level override with `gh variable set CODEX_BOT_AUTHORS --repo ghe.example.com/acme/repo --body "codex-audit-bot[bot]"`', org_warnings[0])
                self.assertNotIn("gh variable set CODEX_BOT_AUTHORS --org", org_warnings[0])

            # When variable scope cannot be verified (e.g. 403 or unconfirmed org lookup), emit manual guidance without --repo/--org write commands.
            with patch.object(upgrade.shutil, "which", return_value="/usr/bin/gh"), \
                    patch.object(upgrade, "_resolve_github_remote", return_value=("github.com", "owner/repo")), \
                    patch.object(upgrade, "_gh_api_json_for_host", side_effect=lambda _g, ep, **_k: ({"owner": {"type": "User", "login": "owner"}}, {}) if ep == "repos/owner/repo" else (None, {"http_status": 403})), \
                    patch.object(doctor_trusted_authors, "check_trusted_bot_authors_human_owner", return_value=fail_check):
                manual_rep, manual_code = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
                self.assertEqual(manual_code, upgrade.EXIT_OK)
                self.assertEqual(len(manual_rep["warnings"]), 1)
                manual_warn = manual_rep["warnings"][0]
                self.assertIn("inspect repository and organization Actions variables for github.com/owner/repo", manual_warn)
                self.assertIn("preserving any dedicated reviewer accounts", manual_warn)
                self.assertNotIn("gh variable set", manual_warn)
                self.assertNotIn("--repo", manual_warn)
                self.assertNotIn("--org", manual_warn)

            with patch.dict(os.environ, {"GH_HOST": "ghe.example.com"}, clear=False), \
                    patch.object(upgrade.shutil, "which", return_value="/usr/bin/gh"), \
                    patch.object(upgrade, "_resolve_github_remote", return_value=("ghe.example.com", "acme/repo")), \
                    patch.object(upgrade, "_gh_api_json_for_host", side_effect=lambda _g, ep, **_k: ({"owner": {"type": "Organization", "login": "acme"}}, {}) if ep == "repos/acme/repo" else (None, {"http_status": 404})), \
                    patch.object(doctor_trusted_authors, "check_trusted_bot_authors_human_owner", return_value=org_fail):
                unconfirmed_org_warnings = upgrade._check_upgrade_bot_authors(repo, {})
                self.assertEqual(len(unconfirmed_org_warnings), 1)
                self.assertIn("inspect repository and organization Actions variables for ghe.example.com/acme/repo", unconfirmed_org_warnings[0])
                self.assertNotIn("gh variable set", unconfirmed_org_warnings[0])

            # Warn status is also surfaced cleanly; pass status produces no warning.
            with patch.object(upgrade.shutil, "which", return_value="/usr/bin/gh"), \
                    patch.object(upgrade, "_resolve_github_remote", return_value=("github.com", "owner/repo")), \
                    patch.object(upgrade, "_gh_api_json_for_host", side_effect=lambda _g, ep, **_k: ({"owner": {"type": "User", "login": "owner"}}, {}) if ep == "repos/owner/repo" else (None, {"http_status": 403})), \
                    patch.object(doctor_trusted_authors, "check_trusted_bot_authors_human_owner", return_value=warn_check):
                w_rep, w_code = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
                self.assertEqual(w_code, upgrade.EXIT_OK)
                self.assertTrue(any("could not inspect CLAUDE_AUDIT_BOT_AUTHORS" in w for w in w_rep["warnings"]))

            with patch.object(upgrade.shutil, "which", return_value="/usr/bin/gh"), \
                    patch.object(upgrade, "_resolve_github_remote", return_value=("github.com", "owner/repo")), \
                    patch.object(upgrade, "_gh_api_json_for_host", side_effect=lambda _g, ep, **_k: ({"owner": {"type": "User", "login": "owner"}}, {}) if ep == "repos/owner/repo" else ({"value": "github-actions[bot]"}, {})), \
                    patch.object(doctor_trusted_authors, "check_trusted_bot_authors_human_owner", return_value=pass_check):
                p_rep, p_code = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True)
                self.assertEqual((p_code, p_rep["warnings"]), (upgrade.EXIT_OK, []))

            # check_bot_authors=False bypasses the helper completely.
            with patch.object(upgrade, "_check_upgrade_bot_authors") as helper_mock:
                skip_rep, skip_code = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True, check_bot_authors=False)
                self.assertEqual((skip_code, skip_rep["warnings"]), (upgrade.EXIT_OK, []))
                helper_mock.assert_not_called()

    def test_upgrade_prunes_retired_vendored_decisions_and_p2_tools_safely(self) -> None:
        retired = [rel for rel, _ in init.RETIRED_PRODUCT_SUPPORT_FILES]
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp), "prune_retired")
            _up = lambda **kw: upgrade.run_upgrade(repo=repo, profile="recommended", no_actionlint=True, check_bot_authors=False, **kw)  # noqa: E731
            # Fresh init never vendors retired decisions/p2 helpers and renders a usable default runtime pin fallback in gate/labeler workflows.
            self.assertFalse(any((repo / rel).exists() for rel in retired))
            workflows = repo / ".github" / "workflows"
            gate_text = (workflows / "code-mower-gate.yml").read_text(encoding="utf-8")
            fallback = f"CODE_MOWER_STANDALONE_REF:-{init._default_thin_reusable_ref()}"
            self.assertIn(fallback, gate_text)
            for labeler in ("codex-audit-labeler.yml", "claude-audit-labeler.yml"):
                self.assertIn(fallback, (workflows / labeler).read_text(encoding="utf-8"), labeler)
            self.assertIn('"head_sha" in inspect.signature(d.collect_decision_records_from_comments).parameters', gate_text)
            for rel, src_name in init.RETIRED_PRODUCT_SUPPORT_FILES: shutil.copy2(ROOT / "src" / "code_mower" / src_name, repo / rel)  # noqa: E701
            custom_user = repo / "tools" / "my_custom_helper.py"; custom_user.write_text("CUSTOM = 1\n", encoding="utf-8")  # noqa: E702
            chk_rep, chk_rc = _up(check=True)
            self.assertEqual((chk_rc, chk_rep["status"], chk_rep["summary"]["removed"], chk_rep["files_removed"]), (upgrade.EXIT_DRIFT, "drift", 4, sorted(retired)))
            self.assertTrue("4 removed" in upgrade.render_upgrade_text(chk_rep) and all((repo / rel).is_file() for rel in retired))
            dry_rep, dry_rc = _up(dry_run=True)
            self.assertEqual((dry_rc, dry_rep["summary"]["removed"], dry_rep["files_removed"]), (upgrade.EXIT_OK, 4, sorted(retired)))
            app_rep, app_rc = _up(apply=True)
            self.assertEqual((app_rc, app_rep["summary"]["removed"], app_rep["files_removed"]), (upgrade.EXIT_OK, 4, sorted(retired)))
            self.assertTrue(not any((repo / rel).exists() for rel in retired) and custom_user.is_file())
            clean_rep, clean_rc = _up(check=True)
            self.assertEqual((clean_rc, clean_rep["summary"]["removed"], clean_rep["files_removed"]), (upgrade.EXIT_OK, 0, []))
            # Locally modified, symlinked, or referenced retired tools fail closed and are never deleted.
            for src_n in ("decisions.py", "p2_cap.py", "p2_gate_bridge.py"):
                shutil.copy2(ROOT / "src" / "code_mower" / src_n, repo / "tools" / src_n)
            (repo / "tools" / "decisions.py").write_text((repo / "tools" / "decisions.py").read_text(encoding="utf-8") + "\n# local edit\n", encoding="utf-8")
            (repo / "scripts").mkdir(exist_ok=True)
            (repo / "scripts" / "use_p2.py").write_text("from tools import p2_cap\n", encoding="utf-8")
            (repo / "tools" / "p2_graduation.py").symlink_to(custom_user)
            guard_rep, guard_rc = _up(apply=True)
            self.assertEqual((guard_rc, guard_rep["files_removed"]), (upgrade.EXIT_OK, ["tools/p2_gate_bridge.py"]))
            self.assertTrue((repo / "tools" / "decisions.py").is_file() and (repo / "tools" / "p2_cap.py").is_file() and (repo / "tools" / "p2_graduation.py").is_symlink() and not (repo / "tools" / "p2_gate_bridge.py").exists())
            self.assertTrue(any("tools/decisions.py" in w and "refused to delete" in w for w in guard_rep["warnings"]) and any("tools/p2_graduation.py" in w and "symlink" in w for w in guard_rep["warnings"]))
            # Locally customized shell wrappers and unreadable retired helpers fail closed without crashing upgrade.
            for n in ("decisions.py", "p2_graduation.py"): (repo / "tools" / n).unlink()  # noqa: E701
            for n in ("decisions.py", "p2_gate_bridge.py"): shutil.copy2(ROOT / "src" / "code_mower" / n, repo / "tools" / n)  # noqa: E701
            wrapper = repo / "tools" / "run_codex_audit_pr.sh"; wrapper.write_text(wrapper.read_text(encoding="utf-8") + "\npython3 tools/decisions.py --help\n", encoding="utf-8")  # noqa: E702
            sh_rep, sh_rc = _up(apply=True); self.assertTrue(sh_rc == upgrade.EXIT_OK and sh_rep["files_removed"] == ["tools/p2_gate_bridge.py"] and (repo / "tools" / "decisions.py").is_file())  # noqa: E702
            unreadable = (repo / "tools" / "p2_graduation.py").resolve(); shutil.copy2(ROOT / "src" / "code_mower" / "p2_graduation.py", unreadable); orig_read_bytes = Path.read_bytes  # noqa: E702
            with patch.object(Path, "read_bytes", autospec=True, side_effect=lambda p: (_ for _ in ()).throw(PermissionError("denied")) if p.resolve() == unreadable else orig_read_bytes(p)):
                unr_rep, unr_rc = _up(check=True)
            self.assertTrue(unr_rc == upgrade.EXIT_OK and unr_rep["files_removed"] == [] and any("tools/p2_graduation.py" in w and "unreadable" in w for w in unr_rep["warnings"]))
            # Unrecognized extensions, shebangless Python, symlinks, Makefile vars, and .github/actions scripts protect helpers; .code-mower/standalone caches do not.
            (repo / "scripts" / "use_p2.py").unlink()
            for fn, body in (("scripts/check-p2.ksh", "#!/usr/bin/env python3\nimport tools as cm_tools\nX = cm_tools.p2_graduation\n"), ("scripts/plain_runner", "import tools as cm\nY = cm.p2_cap\n"), (".code-mower/standalone/cached/ref.py", "from tools import p2_gate_bridge\n")):
                fp = repo / fn; fp.parent.mkdir(parents=True, exist_ok=True); fp.write_text(body, encoding="utf-8")  # noqa: E702
            shutil.copy2(ROOT / "src" / "code_mower" / "p2_gate_bridge.py", repo / "tools" / "p2_gate_bridge.py")
            ext_rep, ext_rc = _up(apply=True); self.assertTrue(ext_rc == upgrade.EXIT_OK and ext_rep["files_removed"] == ["tools/p2_gate_bridge.py"] and (repo / "tools" / "p2_graduation.py").is_file() and (repo / "tools" / "p2_cap.py").is_file())  # noqa: E702
            shutil.copy2(ROOT / "src" / "code_mower" / "p2_gate_bridge.py", repo / "tools" / "p2_gate_bridge.py")
            (repo / "scripts" / "bridge_link.py").symlink_to("../tools/p2_gate_bridge.py"); self.assertEqual(_up(apply=True)[0]["files_removed"], []); (repo / "scripts" / "bridge_link.py").unlink()  # noqa: E702
            (repo / "common.mk").write_text("TOOLS_DIR := tools\n", encoding="utf-8")
            for rel_script, script_body in (
                ("scripts/run_noncanon", "tools/p2_gate_bridge.py\n"),
                ("scripts/run_noncanon", 'DIR=tools\npython3 "$DIR/./p2_gate_bridge.py"\n'),
                ("Makefile", "include common.mk\ncheck:\n\tpython3 $(TOOLS_DIR)/p2_gate_bridge.py\n"),
                ("Makefile", "include common.mk\ncheck:\n\tPYTHONPATH=$(TOOLS_DIR) $(PYTHON) -mp2_gate_bridge\n"),
                (".github/actions/direct/helper.sh", "#!/usr/bin/env bash\npython3 - <<'PY'\nimport sys\nsys.path.insert(\n    0,\n    \"tools\",\n)\nimport p2_gate_bridge\nPY\n"),
                (".github/workflows/helper.sh", "#!/usr/bin/env bash\npython3 -c 'from tools import p2_cap\nfrom tools import p2_gate_bridge'\n"),
                ("scripts/sub_mod.py", 'import subprocess\nsubprocess.run("python3 -m p2_gate_bridge", shell=True, cwd="tools/")\n'),
            ):
                sp = repo / rel_script; sp.parent.mkdir(parents=True, exist_ok=True); sp.write_text(script_body, encoding="utf-8")  # noqa: E702
                self.assertTrue(_up(apply=True)[0]["files_removed"] == [] and (repo / "tools" / "p2_gate_bridge.py").is_file(), msg=rel_script)
                sp.unlink()
            (repo / "common.mk").unlink()
            (repo / "scripts" / "loop_a").symlink_to("loop_b"); (repo / "scripts" / "loop_b").symlink_to("loop_a")  # noqa: E702
            self.assertEqual(_up(check=True)[0]["files_removed"], [])

    def test_sync_antigravity_builder_identity_helper_and_upgrade_wiring(self) -> None:
        base_cfg = "version: 1\nbuilder_identity:\n  labels:\n    builder:codex: codex # comment\n  branch_prefixes:\n    codex/: codex\n  trailers:\n    CODE_MOWER_BUILDER:codex: codex\n"
        synced, changed = upgrade.sync_antigravity_builder_identity(base_cfg)
        self.assertTrue(changed)
        self.assertEqual(upgrade.sync_antigravity_builder_identity(synced), (synced, False))
        parsed = yaml.safe_load(synced)
        self.assertEqual((parsed["builder_identity"]["labels"]["builder:antigravity"], parsed["builder_identity"]["branch_prefixes"]["antigravity/"], parsed["builder_identity"]["trailers"]["CODE_MOWER_BUILDER:antigravity"]), ("antigravity", "antigravity", "antigravity"))
        self.assertIn("builder:codex: codex # comment\n", synced)
        for noop_yaml in (
            "version: 2\nbuilder_identity:\n  labels:\n    builder:codex: codex\n",
            "version: 1\nbuilder_identity: {labels: {builder:codex: codex}}\n",
            "version: 1\nbuilder_identity:\n  labels: {builder:codex: codex}\n  trailers:\n    CODE_MOWER_BUILDER:codex: codex\n",
            "version: 1\nanchor: &a codex\nbuilder_identity:\n  labels:\n    builder:codex: *a\n",
            "version: 1\nbuilder_identity:\n  labels:\n    builder:codex: codex\n    builder:codex: claude\n",
            'version: 1\nbuilder_identity:\n  trailers:\n    "CODE_MOWER_BUILDER: antigravity": custom\n',
            "version: 1\nbuilder_identity:\n  labels:\n    builder:antigravity: custom\n  branch_prefixes:\n    codex/: codex\n",
        ):
            self.assertEqual(upgrade.sync_antigravity_builder_identity(noop_yaml), (noop_yaml, False))
        with tempfile.TemporaryDirectory() as tmp:
            legacy_cfg = config.load_config(EXAMPLE_CONFIG)
            for sec, k in (("labels", "builder:antigravity"), ("branch_prefixes", "antigravity/"), ("trailers", "CODE_MOWER_BUILDER:antigravity")):
                legacy_cfg["builder_identity"][sec].pop(k, None)
            repo = _make_repo(Path(tmp), "legacy_ag", builders=("codex",), cfg_override=legacy_cfg)
            cfg_path = repo / "code-mower.yml"
            stripped = cfg_path.read_text(encoding="utf-8")
            def_r, def_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, no_actionlint=True, check_bot_authors=False)
            self.assertEqual((def_c, def_r["summary"]["updated"]), (upgrade.EXIT_OK, 0))
            with self.assertRaisesRegex(upgrade.UpgradeError, "--sync-builder-identity"):
                upgrade.run_upgrade(repo=repo, pin="v1.17.0", pin_only=True, sync_builder_identity=True, no_actionlint=True, check_bot_authors=False)
            chk_r, chk_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, sync_builder_identity=True, no_actionlint=True, check_bot_authors=False)
            self.assertEqual(chk_c, upgrade.EXIT_DRIFT)
            self.assertNotIn("code-mower.yml", chk_r["preserved_customizations"])
            self.assertTrue(any(f["path"] == "code-mower.yml" and f["status"] == "update" for f in chk_r["files"]))
            orig_plan = upgrade._plan_retired_tool_pruning
            def _race_edit(*a, **kw):
                cfg_path.write_text(stripped + "# concurrent edit\n", encoding="utf-8")
                return orig_plan(*a, **kw)
            with patch.object(upgrade, "_plan_retired_tool_pruning", side_effect=_race_edit), self.assertRaisesRegex(upgrade.UpgradeError, "changed or became non-regular"):
                upgrade.run_upgrade(repo=repo, profile="recommended", apply=True, sync_builder_identity=True, no_actionlint=True, check_bot_authors=False)
            cfg_path.write_text(stripped, encoding="utf-8")
            app_r, app_c = upgrade.run_upgrade(repo=repo, profile="recommended", apply=True, sync_builder_identity=True, no_actionlint=True, check_bot_authors=False)
            self.assertEqual(app_c, upgrade.EXIT_OK)
            after_txt = cfg_path.read_text(encoding="utf-8")
            self.assertTrue(all(t in after_txt for t in ("builder:antigravity: antigravity", "antigravity/: antigravity", "CODE_MOWER_BUILDER:antigravity: antigravity")))
            again_r, again_c = upgrade.run_upgrade(repo=repo, profile="recommended", check=True, sync_builder_identity=True, no_actionlint=True, check_bot_authors=False)
            self.assertEqual((again_c, again_r["summary"]["updated"]), (upgrade.EXIT_OK, 0))

if __name__ == "__main__":
    unittest.main()
