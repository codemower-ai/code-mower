"""Offline unit tests for `code-mower calibration bench` and continuous calibration gate."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import importlib.util, json, os, subprocess, sys, tempfile, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

import yaml

from code_mower import __version__, calibration_suite as cs, cli, code_mower_calibration, replay
from code_mower.providers import provenance as provider_provenance

ROOT = Path(__file__).resolve().parents[1]


def _run_bench(argv: list[str], *, runner=None) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        return code_mower_calibration.main(["bench", *argv], runner=runner), out.getvalue(), err.getvalue()

def _finding(file: str, line: int, severity: str, title: str = "Defect") -> dict[str, object]:
    return {"file": file, "line": line, "severity": severity, "title": title}

def _two_case_fixture(*, claude_findings: list[dict[str, object]], clean_findings: list[dict[str, object]] = (), model: str = "sonnet", harness_version: str = f"{__version__}+cli:2.1.12") -> dict[str, object]:
    cases = cs.default_seeded_suite_cases()
    c_def, c_clean = cases[0], cases[6]
    d0 = c_def.defects[0]
    return {
        "repo": "owner/demo",
        "cases": [
            {"case_id": c_def.case_id, "title": c_def.title, "defects": [{"defect_class": d0.defect_class, "file_path": d0.file_path, "line_start": d0.line_start, "line_end": d0.line_end, "expected_severity": d0.expected_severity}]},
            {"case_id": c_clean.case_id, "title": c_clean.title, "defects": [], "clean_control": True},
        ],
        "runs": [
            {"vendor_id": "claude", "case_id": c_def.case_id, "verdict": "BLOCKED" if claude_findings else "PASS", "findings": list(claude_findings), "model": model, "harness_version": harness_version},
            {"vendor_id": "claude", "case_id": c_clean.case_id, "verdict": "BLOCKED" if clean_findings else "PASS", "findings": list(clean_findings), "model": model, "harness_version": harness_version},
        ],
    }

def _fake_provenance(model: str, tool_version: str):
    def _builder(lane_id: str, _lane: object, *, source: str, include_version_probe: bool = True):
        return ({"schema": provider_provenance.TOOL_PROVENANCE_SCHEMA, "tool_name": lane_id, "tool_version": tool_version, "provider": lane_id, "model": model, "source": source}, {"lane_id": lane_id, "model_known": bool(model), "version_known": bool(tool_version)})
    return _builder


class CalibrationBenchCliTests(unittest.TestCase):
    def test_bench_list_json_and_top_level_cli_routing(self) -> None:
        rc, out, err = _run_bench(["--list", "--json"])
        payload = json.loads(out)
        self.assertEqual((rc, err, payload["schema"], payload["cases_total"]), (0, "", cs.SUITE_CATALOG_SCHEMA, 51))
        top_out = StringIO()
        with redirect_stdout(top_out):
            top_rc = cli.main(["calibration", "bench", "--list", "--markdown"])
        self.assertEqual((top_rc, "case-deadlock-01" in top_out.getvalue()), (0, True))

    def test_bench_gate_passes_healthy_and_fails_closed_on_drift_invalidation_and_parity(self) -> None:
        d0 = cs.default_seeded_suite_cases()[0].defects[0]
        hit, hv = [_finding(d0.file_path, d0.line_start, "P0")], f"{__version__}+cli:2.1.12"
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            healthy_p, base_p = t / "healthy.json", t / "baseline.json"
            healthy_p.write_text(json.dumps(_two_case_fixture(claude_findings=hit, harness_version=hv)), encoding="utf-8")

            # Save atomic baseline from healthy scorecard, then gate against it -> exit 0.
            rc_save, out_save, err_save = _run_bench(["--results-file", str(healthy_p), "--save-baseline", str(base_p), "--json"])
            saved = json.loads(base_p.read_text(encoding="utf-8"))
            self.assertEqual((rc_save, err_save, saved["schema"], saved["parity"]["all_passed"], saved["suite_digest"]), (0, "", cs.SCORECARD_SCHEMA, True, json.loads(out_save)["suite_digest"]))
            rc_ok, out_ok, _ = _run_bench(["--results-file", str(healthy_p), "--baseline", str(base_p), "--gate", "--json"])
            ok_sc = json.loads(out_ok)
            self.assertEqual((rc_ok, ok_sc["parity"]["all_passed"], ok_sc["drift"]["any_invalidated"], ok_sc["drift"]["any_drift_detected"], ok_sc["gate_passed"], ok_sc["gate_failure_reasons"]), (0, True, False, False, True, []))
            # Recall drop -> gate fails closed (exit 1) and does not write --save-baseline.
            drop_p, blocked_save_p = t / "drop.json", t / "blocked_base.json"
            drop_p.write_text(json.dumps(_two_case_fixture(claude_findings=[], harness_version=hv)), encoding="utf-8")
            rc_drop, out_drop, _ = _run_bench(["--results-file", str(drop_p), "--baseline", str(base_p), "--gate", "--save-baseline", str(blocked_save_p), "--json"])
            drop_sc = json.loads(out_drop)
            self.assertEqual((rc_drop, drop_sc["drift"]["any_drift_detected"], blocked_save_p.exists(), "recall_drop" in drop_sc["drift"]["vendors"][0]["reasons"]), (1, True, False, True))
            # FPR spike & uncalibrated CLI/model version bump -> gate fails closed (exit 1).
            fpr_p, bump_p = t / "fpr.json", t / "bump.json"
            fpr_p.write_text(json.dumps(_two_case_fixture(claude_findings=hit, clean_findings=[_finding("src/cache/bounded_lru.py", 12, "P1", "FP")], harness_version=hv)), encoding="utf-8")
            rc_fpr, out_fpr, _ = _run_bench(["--results-file", str(fpr_p), "--baseline", str(base_p), "--gate", "--json"])
            self.assertEqual((rc_fpr, json.loads(out_fpr)["drift"]["any_drift_detected"], "fpr_spike" in json.loads(out_fpr)["drift"]["vendors"][0]["reasons"]), (1, True, True))
            bump_p.write_text(json.dumps(_two_case_fixture(claude_findings=hit, model="sonnet-next", harness_version=f"{__version__}+cli:2.2.0")), encoding="utf-8")
            rc_bump, out_bump, _ = _run_bench(["--results-file", str(bump_p), "--baseline", str(base_p), "--gate", "--json"])
            bump_sc = json.loads(out_bump)
            self.assertEqual((rc_bump, bump_sc["drift"]["any_invalidated"], {"model_changed", "harness_changed"} <= set(bump_sc["drift"]["vendors"][0]["reasons"])), (1, True, True))

            # Symlink or non-directory parent --save-baseline target fails closed cleanly; replay --benchmark --gate & --dry-run --gate.
            link_p, blocker_p = t / "link.json", t / "not_a_dir"
            os.symlink(base_p, link_p)
            blocker_p.write_text("x", encoding="utf-8")
            rc_sym, _, err_sym = _run_bench(["--results-file", str(healthy_p), "--save-baseline", str(link_p)])
            rc_mkd, _, err_mkd = _run_bench(["--results-file", str(healthy_p), "--save-baseline", str(blocker_p / "base.json")])
            self.assertEqual((rc_sym, "symlink" in err_sym, rc_mkd, "failed to write baseline" in err_mkd), (replay.EXIT_ERROR, True, replay.EXIT_ERROR, True))
            rep_out, dry_out = StringIO(), StringIO()
            with redirect_stdout(rep_out):
                rc_rep = replay.main(["--benchmark", "--results-file", str(bump_p), "--baseline", str(base_p), "--gate", "--json"])
            with redirect_stdout(dry_out):
                rc_dry = replay.main(["--benchmark", "--live", "--dry-run", "--gate", "--json"])
            self.assertEqual((rc_rep, json.loads(rep_out.getvalue())["drift"]["any_invalidated"], rc_dry, json.loads(dry_out.getvalue())["error_code"]), (1, True, replay.EXIT_ERROR, "INVALID_ARGS"))
            two_v_base_p = t / "two_v_base.json"
            two_v_base_p.write_text(json.dumps({"vendors": [{"vendor_id": "claude", "model": "sonnet", "harness_version": hv, "recall": 1.0, "clean_control_fpr": 0.0}, {"vendor_id": "codex", "model": "gpt-5.4", "harness_version": hv, "recall": 1.0, "clean_control_fpr": 0.0}]}), encoding="utf-8")
            rc_miss, out_miss, _ = _run_bench(["--results-file", str(healthy_p), "--baseline", str(two_v_base_p), "--gate", "--json"])
            miss_sc = json.loads(out_miss)
            self.assertEqual((rc_miss, miss_sc["gate_passed"], miss_sc["gate_failure_reasons"]), (1, False, ["missing_baseline_vendor"]))
            rc_mtxt, out_mtxt, _ = _run_bench(["--results-file", str(healthy_p), "--baseline", str(two_v_base_p), "--gate"])
            rc_mmd, out_mmd, _ = _run_bench(["--results-file", str(healthy_p), "--baseline", str(two_v_base_p), "--gate", "--markdown"])
            self.assertEqual((rc_mtxt, "Gate: FAIL" in out_mtxt, "missing_baseline_vendor" in out_mtxt, rc_mmd, "## Calibration Gate" in out_mmd, "`missing_baseline_vendor`" in out_mmd), (1, True, True, 1, True, True))
            # Saving baseline against multi-vendor baseline refuses to drop missing vendors; missing provenance fails --gate.
            rc_drop_v, _, err_drop_v = _run_bench(["--results-file", str(healthy_p), "--baseline", str(two_v_base_p), "--save-baseline", str(t / "dropped.json")])
            noprov_p = t / "noprov.json"
            noprov_p.write_text(json.dumps(_two_case_fixture(claude_findings=hit, model=None, harness_version=None)), encoding="utf-8")
            rc_np, out_np, _ = _run_bench(["--results-file", str(noprov_p), "--gate", "--json"])
            self.assertEqual((rc_drop_v, "dropped baseline vendors" in err_drop_v, rc_np, json.loads(out_np)["gate_passed"], "missing_provenance" in json.loads(out_np)["gate_failure_reasons"]), (replay.EXIT_ERROR, True, 1, False, True))
            with mock.patch.object(provider_provenance, "build_provider_lane_tool_provenance", return_value=({"model": "sonnet", "tool_version": "err text"}, {"tool_version_available": False})):
                self.assertEqual(replay._detect_live_provenance(("claude",), (), None)[0]["claude"].harness_version, __version__)

    def test_check_version_bump_unchanged_bumped_and_live_trigger(self) -> None:
        hv = f"{__version__}+cli:2.1.12"
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            base_p = t / "base.json"
            base_p.write_text(json.dumps({"vendors": [{"vendor_id": "claude", "model": "sonnet", "harness_version": hv, "recall": 0.9, "clean_control_fpr": 0.0}]}), encoding="utf-8")

            # Unchanged: exits 0 with version_bump_detected=false and skips live runner.
            with mock.patch.object(provider_provenance, "build_provider_lane_tool_provenance", side_effect=_fake_provenance("sonnet", "2.1.12")):
                rc_same, out_same, _ = _run_bench(["--check-version-bump", "--live", "--baseline", str(base_p), "--json"], runner=lambda _r: (_ for _ in ()).throw(AssertionError("live runner must not execute when unchanged")))
                rc_md, out_md, _ = _run_bench(["--check-version-bump", "--baseline", str(base_p), "--markdown"])
            same = json.loads(out_same)
            self.assertEqual((rc_same, same["schema"], same["version_bump_detected"], same["gate_passed"], same["gate_failure_reasons"], same["live_triggered"], rc_md, "# Code Mower Calibration Version Check" in out_md, "**Gate passed:** `true`" in out_md), (0, replay.VERSION_CHECK_SCHEMA, False, True, [], False, 0, True, True))

            # CLI tool_version bumped (without --live): exits 1 with cli_version_changed and gate_failure_reasons.
            with mock.patch.object(provider_provenance, "build_provider_lane_tool_provenance", side_effect=_fake_provenance("sonnet", "2.2.0")):
                rc_cli, out_cli, _ = _run_bench(["--check-version-bump", "--baseline", str(base_p), "--json"])
            cli_rep = json.loads(out_cli)
            self.assertEqual((rc_cli, cli_rep["version_bump_detected"], cli_rep["gate_passed"], cli_rep["bumped_lanes"], "cli_version_changed" in cli_rep["gate_failure_reasons"]), (1, True, False, ["claude"], True))

            # Missing baseline vendor in --lanes fails closed and does NOT skip live calibration; missing model provenance is indeterminate.
            two_p, nomodel_p = t / "two_base.json", t / "nomodel_base.json"
            two_p.write_text(json.dumps({"vendors": [{"vendor_id": "claude", "model": "sonnet", "harness_version": hv, "recall": 0.9, "clean_control_fpr": 0.0}, {"vendor_id": "codex", "model": "gpt-5.4", "harness_version": hv, "recall": 0.9, "clean_control_fpr": 0.0}]}), encoding="utf-8")
            nomodel_p.write_text(json.dumps({"vendors": [{"vendor_id": "codex", "model": None, "harness_version": hv, "recall": 0.9, "clean_control_fpr": 0.0}]}), encoding="utf-8")
            with mock.patch.object(provider_provenance, "build_provider_lane_tool_provenance", side_effect=_fake_provenance("sonnet", "2.1.12")):
                rc_cov, out_cov, _ = _run_bench(["--check-version-bump", "--lanes", "claude", "--baseline", str(two_p), "--json"])
                cov_runs = 0
                def _cov_runner(_req):
                    nonlocal cov_runs
                    cov_runs += 1
                    return {"verdict": "pass", "findings": []}
                rc_cov_live, _, _ = _run_bench(["--check-version-bump", "--live", "--lanes", "claude", "--baseline", str(two_p), "--json"], runner=_cov_runner)
            cov = json.loads(out_cov)
            self.assertEqual((rc_cov, cov["version_bump_detected"], cov["gate_passed"], cov["missing_baseline_vendors"], "missing_baseline_vendor" in cov["gate_failure_reasons"], rc_cov_live, cov_runs), (1, True, False, ["codex"], True, 1, 51))
            with mock.patch.object(provider_provenance, "build_provider_lane_tool_provenance", side_effect=_fake_provenance("", "2.1.12")):
                rc_nm, out_nm, _ = _run_bench(["--check-version-bump", "--lanes", "codex", "--baseline", str(nomodel_p), "--json"])
            nm = json.loads(out_nm)
            self.assertEqual((rc_nm, nm["version_bump_detected"], nm["gate_passed"], "model_provenance_missing" in nm["gate_failure_reasons"]), (1, True, False, True))

            # Model bumped + --live without --gate still fails closed and refuses to overwrite --save-baseline on parity failure.
            invoked, bad_save_p = 0, t / "rebased.json"
            def fake_live_runner(_req):
                nonlocal invoked
                invoked += 1
                return {"verdict": "pass", "findings": []}
            with mock.patch.object(provider_provenance, "build_provider_lane_tool_provenance", side_effect=_fake_provenance("opus-4-6", "2.1.12")):
                rc_live, out_live, _ = _run_bench(["--check-version-bump", "--live", "--baseline", str(base_p), "--save-baseline", str(bad_save_p), "--json"], runner=fake_live_runner)
            live_sc = json.loads(out_live)
            self.assertEqual((rc_live, invoked, bad_save_p.exists(), live_sc["schema"], live_sc["gate_passed"], "parity_failed" in live_sc["gate_failure_reasons"], live_sc["drift"]["vendors"][0]["model"], live_sc["drift"]["vendors"][0]["harness_version"]), (1, 51, False, cs.SCORECARD_SCHEMA, False, True, "opus-4-6", hv))
            # Missing CLI version probe fails closed (does not report unchanged even if baseline lacks +cli suffix).
            nocliv_p = t / "nocliv.json"
            nocliv_p.write_text(json.dumps({"vendors": [{"vendor_id": "claude", "model": "sonnet", "harness_version": __version__, "recall": 0.9, "clean_control_fpr": 0.0}]}), encoding="utf-8")
            with mock.patch.object(provider_provenance, "build_provider_lane_tool_provenance", side_effect=_fake_provenance("sonnet", "")):
                rc_ncv, out_ncv, _ = _run_bench(["--check-version-bump", "--baseline", str(nocliv_p), "--json"])
            self.assertEqual((rc_ncv, json.loads(out_ncv)["version_bump_detected"], "cli_version_missing" in json.loads(out_ncv)["gate_failure_reasons"]), (1, True, True))

            # Explicit --model / --harness-version override; CLI env override flows to version probe; stale suite baseline fails closed.
            seen_cmds: list[str] = []
            def _capture_spec(lane_id: str, lane: object, *, source: str, include_version_probe: bool = True):
                cfg = lane["provider_config"] if isinstance(lane, dict) else lane.provider_config
                seen_cmds.append(str(cfg.get("command", "")))
                return _fake_provenance("opus-4-6", "9.9.9")(lane_id, lane, source=source, include_version_probe=include_version_probe)
            with mock.patch.dict(os.environ, {"CLAUDE_CLI_PATH": "/opt/custom/claude"}), mock.patch.object(provider_provenance, "build_provider_lane_tool_provenance", side_effect=_capture_spec):
                rc_ovr, out_ovr, _ = _run_bench(["--check-version-bump", "--baseline", str(base_p), "--model", "claude=sonnet", "--harness-version", hv, "--json"])
            self.assertEqual((rc_ovr, json.loads(out_ovr)["version_bump_detected"], seen_cmds), (0, False, ["/opt/custom/claude"]))
            self.assertEqual(replay._format_harness_version(__version__, "/opt/local/bin/claude 1.0"), __version__)
            stale_p = t / "stale_sc.json"
            stale_p.write_text(json.dumps({"schema": cs.SCORECARD_SCHEMA, "suite_id": "seeded-v1", "suite_digest": "0" * 64, "line_tolerance": 5, "cases_total": 1, "vendors": [{"vendor_id": "claude", "cases_evaluated": 1, "recall": 1.0, "clean_control_fpr": 0.0}], "drift": {"vendors": [{"vendor_id": "claude", "model": "sonnet", "harness_version": hv, "reasons": []}]}}), encoding="utf-8")
            with mock.patch.object(provider_provenance, "build_provider_lane_tool_provenance", side_effect=_fake_provenance("sonnet", "2.1.12")):
                rc_stale, _, err_stale = _run_bench(["--check-version-bump", "--baseline", str(stale_p), "--json"])
            self.assertEqual((rc_stale, "incompatible" in err_stale), (replay.EXIT_ERROR, True))

    def test_bench_invalid_flag_combinations_fail_closed(self) -> None:
        for bad in (["--check-version-bump", "--json"], ["--list", "--gate", "--json"], ["--json", "--markdown"], ["--save-baseline", "out.json"], ["--gate"], ["--results-file", "r.json", "--lanes", "claude"], ["--list", "--lanes", "claude"]):
            rc, _, err = _run_bench(bad)
            self.assertEqual((rc, err.startswith("error [")), (replay.EXIT_ERROR, True), bad)


class CalibrationBenchCiAndRehearsalTests(unittest.TestCase):
    def test_ci_hardens_playwright_install_and_verifies_offline_calibration_bench(self) -> None:
        ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
        board_steps = {s["name"]: s for s in ci["jobs"]["board_qualification"]["steps"]}
        install_run = board_steps["Install package and browser test tool"]["run"]
        self.assertIn("playwright@1.63.0", install_run)
        self.assertIn("for attempt in 1 2 3; do", install_run)
        self.assertIn('node "$playwright_cli" install --with-deps chromium', install_run)
        self.assertIn("apt-get update --fix-missing", install_run)
        self.assertIn("exit 1", install_run)

        pkg_steps = {s["name"]: s for s in ci["jobs"]["package_matrix"]["steps"]}
        bench_step = pkg_steps["Offline calibration bench verification"]
        self.assertEqual(bench_step["if"], "matrix.python-version == '3.12' && needs.classify.outputs.docs_only != 'true'")
        self.assertIn("code-mower calibration bench --list --json", bench_step["run"])
        self.assertIn("--results-file", bench_step["run"])
        self.assertIn("--gate --json", bench_step["run"])

    def test_calibration_bench_workflow_security_and_gating(self) -> None:
        raw = (ROOT / ".github/workflows/calibration-bench.yml").read_text(encoding="utf-8")
        wf = yaml.safe_load(raw)
        ci_raw = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertEqual(wf["permissions"], {"contents": "read"})
        triggers = wf.get("on", wf.get(True))
        self.assertEqual(triggers["schedule"], [{"cron": "0 13 * * 1"}])
        inputs = triggers["workflow_dispatch"]["inputs"]
        self.assertEqual((inputs["lanes"]["default"], inputs["live"]["type"], inputs["live"]["default"], inputs["codex_model"]["default"]), ("claude,codex", "boolean", False, ""))

        offline, live = wf["jobs"]["offline_catalog"], wf["jobs"]["live_bench"]
        self.assertEqual((offline["runs-on"], live["runs-on"]), ("ubuntu-latest", ["self-hosted", "macOS", "code-mower-lane"]))
        self.assertEqual(offline["outputs"]["is_exact_default_branch"], "${{ steps.branch_guard.outputs.is_exact_default_branch }}")
        self.assertIn('[ "${GITHUB_REF}" = "refs/heads/${DEFAULT_BRANCH}" ]', offline["steps"][0]["run"])
        self.assertIn("needs.offline_catalog.outputs.is_exact_default_branch == 'true'", live["if"])
        self.assertIn("vars.CALIBRATION_BENCH_ENABLED == 'true'", live["if"])
        self.assertIn("github.event_name == 'workflow_dispatch' && inputs.live == true", live["if"])
        self.assertIn('[ "${GITHUB_REF}" != "refs/heads/${DEFAULT_BRANCH}" ]', live["steps"][0]["run"])
        for ref, want_ok in (("refs/heads/main", True), ("refs/heads/MAIN", False)):
            res = subprocess.run(["/bin/bash", "-c", live["steps"][0]["run"]], env={"GITHUB_REF": ref, "DEFAULT_BRANCH": "main"}, capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode == 0, want_ok, ref)
        for job in (offline, live):
            for val in (job.get("env") or {}).values():
                self.assertNotIn("runner.", str(val))
            for step in job["steps"]:
                uses = step.get("uses", "")
                if uses:
                    self.assertRegex(uses, r"^[^@\s]+@[0-9a-f]{40}$")
                    self.assertIn(uses, ci_raw)
                    if uses.startswith("actions/checkout@"):
                        self.assertIs(step.get("with", {}).get("persist-credentials"), False)
                run_body = step.get("run", "")
                self.assertNotRegex(run_body, r"\$\{\{\s*(?:github\.event\.)?inputs\.")
        live_run = next(s["run"] for s in live["steps"] if "calibration bench --live" in s.get("run", ""))
        self.assertIn("--check-version-bump --baseline", live_run)
        self.assertIn("args+=(--gate)", live_run)
        self.assertIn("BENCH_LANES", live_run)
        self.assertIn("^(claude|codex|antigravity)(,(claude|codex|antigravity))*$", live_run)
        self.assertIn("BENCH_CODEX_MODEL", live_run)
        self.assertIn('[[ ",${BENCH_LANES}," == *",codex,"* ]]', live_run)
        self.assertIn("unset BENCH_CODEX_MODEL || true", live_run)
        pre_venv = live_run.split('venv_dir="$RUNNER_TEMP/calibration-bench-venv"', 1)[0]
        base_env = {"USER": "ci", "LOGNAME": "ci", "SHELL": "/bin/bash", "LANG": "C.UTF-8"}
        for lanes, c_model, want_ok, want_arg in (("claude", "bad model!", True, False), ("claude", "gpt-5.4", True, False), ("claude,codex", "gpt-5.4", True, True), ("claude,codex", "", False, False)):
            res = subprocess.run(["/bin/bash", "-c", f'{pre_venv}\nprintf "%s\\n" "${{args[@]}}"'], env={**base_env, "BENCH_LANES": lanes, "BENCH_CODEX_MODEL": c_model}, capture_output=True, text=True, check=False)
            self.assertEqual((res.returncode == 0, "--model" in res.stdout), (want_ok, want_arg), (lanes, c_model))
        upload = next(s for s in live["steps"] if str(s.get("uses", "")).startswith("actions/upload-artifact@"))
        self.assertEqual(upload["with"]["path"], "${{ runner.temp }}/calibration-bench/scorecard.md")

    def test_rehearse_release_runs_offline_calibration_bench_catalog_check(self) -> None:
        src = (ROOT / "scripts/rehearse_release.py").read_text(encoding="utf-8")
        self.assertIn('cli(py, "calibration", "bench", "--list", "--json")', src)
        self.assertIn('checks.append("offline_calibration_bench_suite_catalog")', src)

        cand_spec = importlib.util.spec_from_file_location("release_candidate_test", ROOT / "scripts/release_candidate.py")
        cand_mod = importlib.util.module_from_spec(cand_spec)
        cand_spec.loader.exec_module(cand_mod)
        self.assertIn("offline_calibration_bench_suite_catalog", cand_mod.REHEARSAL_CHECKS)
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            manifest = {"source_sha": "a" * 40, "artifacts": {"code_mower-2.3.0-py3-none-any.whl": "b" * 64}}
            (t / "rehearsal.json").write_text(json.dumps({"schema": cand_mod.REHEARSAL_SCHEMA, "status": "pass", "source_sha": "a" * 40, "artifact_sha256": "b" * 64, "checks": [c for c in cand_mod.REHEARSAL_CHECKS if c != "offline_calibration_bench_suite_catalog"]}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "missing required rehearsal checks"):
                cand_mod.verify_rehearsal(t, manifest)
        reh_spec = importlib.util.spec_from_file_location("rehearse_release_test", ROOT / "scripts/rehearse_release.py")
        reh_mod = importlib.util.module_from_spec(reh_spec)
        with mock.patch.dict(sys.modules, {"release_candidate": cand_mod}):
            reh_spec.loader.exec_module(reh_mod)
        code = reh_mod.installed_code(f"import sys\nsys.path.insert(0, {str(ROOT / 'src')!r})\nfrom code_mower.cli import main\nraise SystemExit(main(sys.argv[1:]))")
        proc = subprocess.run([sys.executable, "-I", "-c", code, "calibration", "bench", "--list", "--json"], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        catalog = json.loads(proc.stdout)
        self.assertEqual((catalog["schema"], catalog["read_only"], catalog["egress"], catalog["cases_total"]), (cs.SUITE_CATALOG_SCHEMA, True, "none", 51))
        self.assertTrue(all(case.get("has_seeded_diff") is True for case in catalog["cases"]))


if __name__ == "__main__":
    unittest.main()
