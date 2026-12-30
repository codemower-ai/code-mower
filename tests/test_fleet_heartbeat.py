"""Offline unit tests for `code-mower fleet heartbeat`."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from code_mower import cli, doctor_fleet, fleet_exec, fleet_heartbeat
from code_mower.doctor_checks.models import STATUS_FAIL, STATUS_PASS, STATUS_SKIP, STATUS_WARN, DoctorCheck

T0 = datetime(2026, 4, 16, 9, 0, 0, tzinfo=timezone.utc)
def _doc(*checks: DoctorCheck, repos: tuple[str, ...] = ("owner/repo",)) -> doctor_fleet.FleetReport:
    return doctor_fleet.FleetReport("2.1.0", "a" * 40, repos, checks, 10)
def _smoke(*items: tuple[str, bool, str], venv_issues: list[str] | None = None) -> dict:
    checks = [{"provider": p, "ok": ok, "status": st, "detail": "raw detail"} for p, ok, st in items]
    all_ok = bool(checks) and all(c["ok"] for c in checks)
    return {"ok": all_ok, "status": "ok" if all_ok else "failed", "checks": checks, **({"venv_issues": venv_issues} if venv_issues else {})}


class FleetHeartbeatTests(unittest.TestCase):
    def test_all_transitions_and_remind_after_hours(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            ok_doc = lambda **_k: _doc(DoctorCheck("fleet.repo.owner/repo.version_pin", STATUS_PASS, "ok"), DoctorCheck("fleet.cloud_gate", STATUS_SKIP, "skip"))  # noqa: E731
            ok_smoke = lambda **_k: _smoke(("claude", True, "ok"), ("codex", True, "ok"))  # noqa: E731
            fail_a = lambda **_k: _doc(DoctorCheck("fleet.repo.owner/repo.version_pin", STATUS_FAIL, "drift"))  # noqa: E731
            fail_b = lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_FAIL, "down"))  # noqa: E731
            warn_a = lambda **_k: _doc(DoctorCheck("fleet.agent_rules", STATUS_WARN, "skipped"))  # noqa: E731
            run = lambda doc, smk, hrs, **kw: fleet_heartbeat.run_fleet_heartbeat(state_file=state, fleet_doctor_fn=doc, runners_smoke_fn=smk, now_fn=lambda: T0 + timedelta(hours=hrs), env={}, home=Path(tmp), **kw)  # noqa: E731

            r1 = run(ok_doc, ok_smoke, 0)
            self.assertEqual((r1["status"], r1["transition"], r1["should_notify"], stat.S_IMODE(os.stat(state).st_mode)), ("ok", "initial_ok", False, 0o600))
            self.assertEqual((run(ok_doc, ok_smoke, 1)["transition"], run(ok_doc, ok_smoke, 1)["should_notify"]), ("steady_ok", False))
            self.assertEqual((run(fail_a, ok_smoke, 2)["transition"], run(fail_a, ok_smoke, 3)["transition"]), ("degraded", "steady_unhealthy"))
            r4b = run(fail_a, ok_smoke, 10, remind_after_hours=24)
            r4c = run(fail_a, ok_smoke, 26, remind_after_hours=24)
            self.assertEqual((r4b["should_notify"], r4b["reminder_due"], r4c["should_notify"], r4c["reminder_due"]), (False, False, True, True))
            self.assertEqual((run(fail_b, ok_smoke, 27)["transition"], run(warn_a, ok_smoke, 28)["transition"], run(ok_doc, ok_smoke, 29)["transition"]), ("changed", "changed", "recovered"))
            rw = fleet_heartbeat.run_fleet_heartbeat(state_file=Path(tmp) / "warn.json", fleet_doctor_fn=ok_doc, runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok"), venv_issues=["missing"]), now_fn=lambda: T0, env={})
            self.assertEqual((rw["status"], rw["transition"], rw["should_notify"], rw["warning_checks"]), ("warn", "degraded", True, ["smoke.venv"]))

    def test_notification_gating_concurrency_and_check_only_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "hb.json"
            ok_doc = lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_PASS, "ok"))  # noqa: E731
            bad_doc = lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_FAIL, "down"))  # noqa: E731
            ok_smoke = lambda **_k: _smoke(("claude", True, "ok"))  # noqa: E731
            posted: list[tuple[str, int, str]] = []
            ok_post = lambda repo, num, body, **_k: (posted.append((repo, num, body)) or None)  # noqa: E731

            # Check-only unhealthy run must not suppress first --github-issue --apply alert.
            fleet_heartbeat.run_fleet_heartbeat(state_file=state, fleet_doctor_fn=bad_doc, runners_smoke_fn=ok_smoke, now_fn=lambda: T0, env={})
            prev = fleet_heartbeat.run_fleet_heartbeat(state_file=state, github_issue="owner/repo#42", apply=False, fleet_doctor_fn=bad_doc, runners_smoke_fn=ok_smoke, notify_issue_fn=ok_post, now_fn=lambda: T0, env={})
            self.assertEqual((prev["should_notify"], prev["notification"]["sent"], prev["state_updated"], len(posted)), (True, False, False, 0))
            dr = fleet_heartbeat.run_fleet_heartbeat(state_file=state, github_issue="owner/repo#42", apply=True, dry_run=True, fleet_doctor_fn=bad_doc, runners_smoke_fn=ok_smoke, notify_issue_fn=ok_post, now_fn=lambda: T0, env={})
            self.assertEqual((dr["notification"]["sent"], dr["state_updated"]), (False, False))
            fail_del = fleet_heartbeat.run_fleet_heartbeat(state_file=state, github_issue="owner/repo#42", apply=True, fleet_doctor_fn=bad_doc, runners_smoke_fn=ok_smoke, notify_issue_fn=lambda *_a, **_k: "HTTP 502", now_fn=lambda: T0, env={})
            self.assertEqual((fail_del["notification"]["sent"], fail_del["notification"]["error"], fail_del["state_updated"]), (False, "HTTP 502", False))

            # Concurrent apply runs serialize on lock so only one transition comment is posted.
            barrier = threading.Barrier(2)
            def _synced_doc(**_k):
                barrier.wait(timeout=5)
                return _doc(DoctorCheck("fleet.runners", STATUS_FAIL, "down"))
            with ThreadPoolExecutor(max_workers=2) as pool:
                futs = [pool.submit(fleet_heartbeat.run_fleet_heartbeat, state_file=state, github_issue="owner/repo#42", apply=True, fleet_doctor_fn=_synced_doc, runners_smoke_fn=ok_smoke, notify_issue_fn=ok_post, now_fn=lambda: T0, env={}) for _ in range(2)]
                results = [f.result() for f in futs]
            self.assertEqual((len(posted), sum(r["notification"]["sent"] for r in results)), (1, 1))

            # Isolated per-target & per-GH_HOST state: ghe.example.com#42 still degrades while github.com#42 is already failing.
            chk = fleet_heartbeat.run_fleet_heartbeat(state_file=state, fleet_doctor_fn=ok_doc, runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=1), env={})
            other_deg = fleet_heartbeat.run_fleet_heartbeat(state_file=state, github_issue="owner/repo#99", apply=True, fleet_doctor_fn=bad_doc, runners_smoke_fn=ok_smoke, notify_issue_fn=ok_post, now_fn=lambda: T0 + timedelta(hours=1), env={})
            ghe42 = fleet_heartbeat.run_fleet_heartbeat(state_file=state, github_issue="owner/repo#42", apply=True, fleet_doctor_fn=bad_doc, runners_smoke_fn=ok_smoke, notify_issue_fn=ok_post, now_fn=lambda: T0 + timedelta(hours=1), env={"GH_HOST": "ghe.example.com"})
            tkeys = set(fleet_heartbeat.load_heartbeat_state(state)["targets"])
            self.assertTrue(any(k.startswith("issue:github.com/owner/repo#42::") for k in tkeys) and any(k.startswith("issue:ghe.example.com/owner/repo#42::") for k in tkeys))
            self.assertEqual((chk["transition"], other_deg["transition"], ghe42["transition"], ghe42["should_notify"], ghe42["notification"]["sent"], len(posted)), ("recovered", "degraded", "degraded", True, True, 3))
            rec42 = fleet_heartbeat.run_fleet_heartbeat(state_file=state, github_issue="owner/repo#42", apply=True, fleet_doctor_fn=ok_doc, runners_smoke_fn=ok_smoke, notify_issue_fn=ok_post, now_fn=lambda: T0 + timedelta(hours=2), env={})
            rec99 = fleet_heartbeat.run_fleet_heartbeat(state_file=state, github_issue="owner/repo#99", apply=True, fleet_doctor_fn=ok_doc, runners_smoke_fn=ok_smoke, notify_issue_fn=ok_post, now_fn=lambda: T0 + timedelta(hours=2), env={})
            self.assertEqual((rec42["transition"], rec99["transition"], len(posted)), ("recovered", "recovered", 5))

    def test_offline_skip_smoke_no_false_recovery_and_secret_hygiene(self) -> None:
        secret_a, secret_b = "ghp_" + "SecretTokenValue9876543210", "sk-ant-" + "VerySecretProviderKey12345"
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "hb.json"
            ok_doc = lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_PASS, "ok"))  # noqa: E731
            bad_doc = lambda **_k: _doc(DoctorCheck("fleet.credentials.owner/repo", STATUS_FAIL, f"leaked {secret_a}", detail={"raw": secret_a}))  # noqa: E731
            bad_smoke = lambda **_k: {"ok": False, "status": "failed", "checks": [{"provider": "claude", "ok": False, "status": "auth_error", "detail": secret_b}]}  # noqa: E731
            base_env = {"CODE_MOWER_CONFIG_DIR": tmp}
            res = fleet_heartbeat.run_fleet_heartbeat(state_file=state, fleet_doctor_fn=bad_doc, runners_smoke_fn=bad_smoke, now_fn=lambda: T0, env=base_env)
            md = fleet_heartbeat.render_heartbeat_markdown(res)
            blob = json.dumps(res) + "\n" + state.read_text(encoding="utf-8") + "\n" + md
            self.assertNotIn(secret_a, blob)
            self.assertNotIn(secret_b, blob)
            self.assertNotIn(tmp, md)
            # Narrowing scope blocks false recovery and preserves prior failures without freezing state; broader scope confirms recovery.
            inc1 = fleet_heartbeat.run_fleet_heartbeat(state_file=state, skip_smoke=True, fleet_doctor_fn=ok_doc, now_fn=lambda: T0 + timedelta(hours=1), env=base_env)
            inc_p = fleet_heartbeat.run_fleet_heartbeat(state_file=state, providers="codex", fleet_doctor_fn=ok_doc, runners_smoke_fn=lambda **_k: _smoke(("codex", True, "ok")), now_fn=lambda: T0 + timedelta(hours=1), env=base_env)
            other_ok = fleet_heartbeat.run_fleet_heartbeat(state_file=state, fleet_doctor_fn=lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_PASS, "ok"), repos=("owner/other",)), runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok"), ("codex", True, "ok")), now_fn=lambda: T0 + timedelta(hours=1), env=base_env)
            rem_ok = fleet_heartbeat.run_fleet_heartbeat(state_file=state, runners_host="LOCAL", fleet_doctor_fn=ok_doc, runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok"), ("codex", True, "ok")), now_fn=lambda: T0 + timedelta(hours=1), env=base_env)
            skip_r = fleet_heartbeat.run_fleet_heartbeat(state_file=state, fleet_doctor_fn=lambda **_k: _doc(DoctorCheck("fleet.repos", STATUS_SKIP, "skip")), runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok")), now_fn=lambda: T0 + timedelta(hours=1), env=base_env)
            self.assertEqual((inc1["transition"], inc_p["transition"], other_ok["transition"], rem_ok["transition"], skip_r["transition"]), ("incomplete", "incomplete", "initial_ok", "initial_ok", "incomplete"))
            part_doc = lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_FAIL, "down"))  # noqa: E731
            new_fail = fleet_heartbeat.run_fleet_heartbeat(state_file=state, skip_smoke=True, fleet_doctor_fn=part_doc, now_fn=lambda: T0 + timedelta(hours=1), env=base_env)
            dup_fail = fleet_heartbeat.run_fleet_heartbeat(state_file=state, skip_smoke=True, fleet_doctor_fn=part_doc, now_fn=lambda: T0 + timedelta(hours=2), env=base_env)
            still_inc = fleet_heartbeat.run_fleet_heartbeat(state_file=state, skip_smoke=True, fleet_doctor_fn=ok_doc, now_fn=lambda: T0 + timedelta(hours=3), env=base_env)
            run_err = fleet_heartbeat.run_fleet_heartbeat(state_file=state, fleet_doctor_fn=ok_doc, runners_smoke_fn=lambda **_k: (_ for _ in ()).throw(fleet_exec.RunnerError("ssh timeout")), now_fn=lambda: T0 + timedelta(hours=3), env=base_env)
            self.assertEqual((new_fail["transition"], new_fail["failing_checks"], dup_fail["transition"], still_inc["transition"], run_err["failing_checks"]), ("changed", ["fleet.runners", "smoke.claude"], "steady_unhealthy", "incomplete", ["smoke.claude", "smoke.runner"]))
            broader_rec = fleet_heartbeat.run_fleet_heartbeat(state_file=state, runners_host="local", fleet_doctor_fn=lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_PASS, "ok"), repos=("owner/repo", "owner/other")), runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok"), ("codex", True, "ok")), now_fn=lambda: T0 + timedelta(hours=4), env=base_env)
            self.assertEqual((broader_rec["transition"], broader_rec["should_notify"], broader_rec["state_updated"]), ("recovered", True, True))
            off_state, smoke_called = Path(tmp) / "off.json", []
            fleet_heartbeat.run_fleet_heartbeat(state_file=off_state, offline=True, fleet_doctor_fn=bad_doc, runners_smoke_fn=lambda **_k: smoke_called.append(1) or {}, now_fn=lambda: T0, env=base_env)
            off_rec = fleet_heartbeat.run_fleet_heartbeat(state_file=off_state, offline=False, fleet_doctor_fn=ok_doc, runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok"), ("codex", True, "ok")), now_fn=lambda: T0 + timedelta(hours=1), env=base_env)
            self.assertEqual((off_rec["transition"], off_rec["should_notify"], smoke_called), ("recovered", True, []))
            loc_state = Path(tmp) / "loc.json"
            fleet_heartbeat.run_fleet_heartbeat(state_file=loc_state, fleet_doctor_fn=lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_PASS, "ok"), repos=("owner/repo", "owner/other")), runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok")), now_fn=lambda: T0 - timedelta(hours=1), env=base_env)
            fleet_heartbeat.run_fleet_heartbeat(state_file=loc_state, runners_host="local", fleet_doctor_fn=lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_FAIL, "down")), runners_smoke_fn=bad_smoke, now_fn=lambda: T0, env=base_env)
            fleet_heartbeat.run_fleet_heartbeat(state_file=loc_state, fleet_doctor_fn=lambda **_k: _doc(DoctorCheck("fleet.agent_rules", STATUS_FAIL, "drift"), repos=("owner/other",)), runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok")), now_fn=lambda: T0, env=base_env)
            ghe_loc = fleet_heartbeat.run_fleet_heartbeat(state_file=loc_state, fleet_doctor_fn=ok_doc, runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok")), now_fn=lambda: T0 + timedelta(hours=1), env={**base_env, "GH_HOST": "ghe.example.com"})
            mix_inc = fleet_heartbeat.run_fleet_heartbeat(state_file=loc_state, fleet_doctor_fn=lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_SKIP, "skip"), repos=("owner/repo", "owner/other")), runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok")), now_fn=lambda: T0 + timedelta(hours=1), env=base_env)
            sup_doc = lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_FAIL, "down"), repos=("owner/repo", "owner/other"))  # noqa: E731
            sup1 = fleet_heartbeat.run_fleet_heartbeat(state_file=loc_state, fleet_doctor_fn=sup_doc, runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok")), now_fn=lambda: T0 + timedelta(hours=2), env=base_env)
            sup2 = fleet_heartbeat.run_fleet_heartbeat(state_file=loc_state, fleet_doctor_fn=sup_doc, runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok")), now_fn=lambda: T0 + timedelta(hours=3), env=base_env)
            sym_rec = fleet_heartbeat.run_fleet_heartbeat(state_file=loc_state, fleet_doctor_fn=lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_PASS, "ok"), repos=("owner/repo", "owner/other")), runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok")), now_fn=lambda: T0 + timedelta(hours=4), env=base_env)
            self.assertEqual((ghe_loc["transition"], mix_inc["transition"], sup1["transition"], sup2["transition"], sup2["should_notify"], sym_rec["transition"]), ("initial_ok", "incomplete", "changed", "steady_unhealthy", False, "recovered"))
            big_md = fleet_heartbeat.render_heartbeat_markdown({**res, "failing_checks": [f"fleet.repo.owner/r{i}.pin" for i in range(60)]})
            self.assertTrue("... and 30 more" in big_md and len(big_md.encode("utf-8")) <= fleet_heartbeat.MAX_COMMENT_BYTES)
            leg_state, leg_entry = Path(tmp) / "leg.json", {"status": "fail", "fingerprint": "sha256:old", "failing_checks": ["smoke.claude"], "warning_checks": [], "checked_at": "2026-04-16T08:00:00Z", "scope": {"repos": ["owner/repo"], "runners_host": "local", "cloud_gate_url": "", "offline": False, "skip_smoke": False, "smoke_providers": ["claude"]}}
            fleet_heartbeat.run_fleet_heartbeat(state_file=leg_state, fleet_doctor_fn=ok_doc, runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok")), now_fn=lambda: T0 - timedelta(hours=1), env=base_env)
            cur_leg = fleet_heartbeat.load_heartbeat_state(leg_state)
            fleet_heartbeat.save_heartbeat_state(leg_state, {**cur_leg, "targets": {**cur_leg["targets"], "local::old": leg_entry, "issue:owner/repo#42::old": leg_entry}})
            leg_inc = fleet_heartbeat.run_fleet_heartbeat(state_file=leg_state, skip_smoke=True, fleet_doctor_fn=ok_doc, now_fn=lambda: T0, env=base_env)
            leg_rec = fleet_heartbeat.run_fleet_heartbeat(state_file=leg_state, fleet_doctor_fn=ok_doc, runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok")), now_fn=lambda: T0 + timedelta(hours=1), env=base_env)
            leg_iss = fleet_heartbeat.run_fleet_heartbeat(state_file=leg_state, github_issue="owner/repo#42", apply=True, fleet_doctor_fn=ok_doc, runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok")), notify_issue_fn=lambda *_a, **_k: None, now_fn=lambda: T0 + timedelta(hours=1), env=base_env)
            self.assertEqual((leg_inc["transition"], leg_rec["transition"], leg_iss["transition"], "local::old" in fleet_heartbeat.load_heartbeat_state(leg_state)["targets"]), ("incomplete", "recovered", "recovered", False))
            with self.assertRaises(ValueError): fleet_heartbeat.run_fleet_heartbeat(state_file=state, offline=True, github_issue="owner/repo#1", apply=True, fleet_doctor_fn=ok_doc, env={})  # noqa: E701
            res_err = fleet_heartbeat.run_fleet_heartbeat(state_file=Path(tmp) / "err.json", fleet_doctor_fn=ok_doc, runners_smoke_fn=lambda **_k: (_ for _ in ()).throw(fleet_exec.RunnerError("ssh timeout")), now_fn=lambda: T0, env={})
            self.assertEqual((res_err["status"], res_err["failing_checks"]), ("fail", ["smoke.runner"]))

    def test_state_safety_symlinks_fifo_corrupt_and_size_bound(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, real = Path(tmp), Path(tmp) / "real.json"
            real.write_text("{}", encoding="utf-8")
            sym_file, sym_dir, fifo = root / "link.json", root / "link_dir", root / "pipe.json"
            sym_file.symlink_to(real); sym_dir.symlink_to(root); os.mkfifo(fifo)  # noqa: E702
            sample = {"schema_version": fleet_heartbeat.SCHEMA_VERSION, "status": "ok", "fingerprint": "ok"}
            for fn in (lambda: fleet_heartbeat.load_heartbeat_state(sym_file), lambda: fleet_heartbeat.save_heartbeat_state(sym_file, sample), lambda: fleet_heartbeat.load_heartbeat_state(sym_dir / "s.json"), lambda: fleet_heartbeat.save_heartbeat_state(sym_dir / "s.json", sample), lambda: fleet_heartbeat.load_heartbeat_state(fifo)):
                with self.assertRaises(ValueError): fn()  # noqa: E701
            for name, content in (("corrupt.json", "{bad"), ("unhashable.json", json.dumps({"schema_version": fleet_heartbeat.SCHEMA_VERSION, "status": [], "fingerprint": "ok"})), ("badlist.json", json.dumps({"schema_version": fleet_heartbeat.SCHEMA_VERSION, "status": "fail", "fingerprint": "sha256:x", "failing_checks": 123})), ("big.json", "x" * (fleet_heartbeat.MAX_STATE_BYTES + 10))):
                (p := root / name).write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError): fleet_heartbeat.load_heartbeat_state(p)  # noqa: E701
            with self.assertRaises(ValueError): fleet_heartbeat.save_heartbeat_state(root / "huge.json", {**sample, "status": "fail", "fingerprint": "sha256:abc", "failing_checks": [f"fleet.repo.owner/r{i}.pin" + "x" * 100 for i in range(900)]})  # noqa: E701
            many_ok = {f"local::ok{i}": {"status": "ok", "fingerprint": "ok", "checked_at": f"2026-04-{i+1:02d}T09:00:00Z"} for i in range(20)}
            many_ok["local::bad"] = {"status": "fail", "fingerprint": "sha256:x", "failing_checks": ["smoke.claude"], "checked_at": "2026-01-01T00:00:00Z"}
            fleet_heartbeat.save_heartbeat_state(pruned := root / "pruned.json", {**sample, "targets": many_ok}, keep_key="local::bad")
            self.assertIn("local::bad", fleet_heartbeat.load_heartbeat_state(pruned)["targets"])

    def test_launchd_plist_gh_comment_and_cli_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            xml = fleet_heartbeat.render_launchd_plist(program=["/opt/bin/code-mower"], runners_host="runner.example.internal", target_version="2.1.0", providers="claude,codex", timeout=20.0, smoke_timeout=45.0, state_file=Path("rel-state.json"), github_issue="owner/repo#1384", apply=True, dry_run=True, strict=True, log_dir=Path(tmp), env={"PATH": "/usr/bin:/bin", "CODE_MOWER_STATE_DIR": tmp, "GITHUB_TOKEN": "ignored"})
            data = plistlib.loads(xml.encode("utf-8"))
            self.assertEqual((data["Label"], data["StartCalendarInterval"], data["RunAtLoad"]), (fleet_heartbeat.LAUNCHD_LABEL, {"Hour": 9, "Minute": 0}, False))
            pargs = data["ProgramArguments"]
            self.assertTrue({"--dry-run", "--strict", "--target-version", os.path.abspath("rel-state.json")} <= set(pargs) and "--apply" not in pargs)
            self.assertTrue(data["EnvironmentVariables"]["CODE_MOWER_STATE_DIR"] == tmp and "GITHUB_TOKEN" not in data["EnvironmentVariables"])
            def_plist = plistlib.loads(fleet_heartbeat.render_launchd_plist(program=["/opt/bin/code-mower"], home=Path(tmp), env={"PATH": "/usr/bin:/bin"}).encode("utf-8"))
            self.assertTrue(def_plist["StandardOutPath"].endswith("/Library/Logs/code-mower-fleet-heartbeat.out.log"))
            for bad_fn in (lambda: fleet_heartbeat.render_launchd_plist(hour=24), lambda: fleet_heartbeat.render_launchd_plist(env={"CODE_MOWER_CLOUD_GATE_URL": "https://u:p@gate.example.com"}), lambda: fleet_heartbeat.parse_github_issue("owner/repo")):
                with self.assertRaises(ValueError): bad_fn()  # noqa: E701

            seen: list[tuple[list[str], str, int]] = []
            def _fake_run(argv, **_k):
                p = Path(argv[argv.index("--body-file") + 1])
                seen.append((list(argv), p.read_text(encoding="utf-8"), stat.S_IMODE(os.stat(p).st_mode)))
                return subprocess.CompletedProcess(argv, 0, "", "")
            self.assertIsNone(fleet_heartbeat._default_post_github_issue_comment("owner/repo", 99, "hello md", timeout=5.0, env={}, run=_fake_run))
            self.assertEqual((seen[0][0][1:6], seen[0][1], seen[0][2]), (["issue", "comment", "99", "--repo", "owner/repo"], "hello md", 0o600))
            self.assertEqual(fleet_heartbeat._default_post_github_issue_comment("owner/repo", 99, "hi", timeout=5.0, env={}, run=lambda argv, **_k: subprocess.CompletedProcess(argv, 1, "", "HTTP 403 secret")), "HTTP 403")

            with redirect_stdout(buf := io.StringIO()):
                self.assertEqual(cli.main(["fleet", "heartbeat", "--print-launchd-plist", "--github-issue", "owner/repo#7", "--offline", "--dry-run"]), 0)
            self.assertIn("<string>--dry-run</string>", buf.getvalue())
            fake_res = {"schema_version": fleet_heartbeat.SCHEMA_VERSION, "mode": "check", "checked_at": "2026-04-16T09:00:00Z", "status": "warn", "previous_status": "ok", "transition": "degraded", "should_notify": True, "reminder_due": False, "fingerprint": "sha256:abc", "previous_fingerprint": "ok", "failing_checks": [], "warning_checks": ["fleet.repos"], "counts": {}, "state_file": "x", "state_updated": True, "notification": {"mode": "none", "target": None, "sent": False, "error": None}}
            with patch.object(fleet_heartbeat, "run_fleet_heartbeat", return_value=fake_res):
                with redirect_stdout(jbuf := io.StringIO()):
                    self.assertEqual(doctor_fleet.main_fleet(["heartbeat", "--json"]), 0)
                with redirect_stdout(tbuf := io.StringIO()):
                    self.assertEqual(doctor_fleet.main_fleet(["heartbeat", "--strict"]), 1)
            self.assertEqual(json.loads(jbuf.getvalue())["transition"], "degraded")
            self.assertIn("Status: warn", tbuf.getvalue())
            with redirect_stderr(ebuf := io.StringIO()):
                self.assertEqual(fleet_heartbeat.main(["--github-issue", "bad"]), 1)
            self.assertIn("invalid --github-issue", ebuf.getvalue())

    def test_stale_covered_entries_do_not_retrigger_transitions_and_prune_on_persist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state, base_env = Path(tmp) / "stale.json", {"CODE_MOWER_CONFIG_DIR": tmp}
            broad_ok = lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_PASS, "ok"), repos=("owner/repo", "owner/other"))  # noqa: E731
            narrow_fail = lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_FAIL, "down"), repos=("owner/repo",))  # noqa: E731
            ok_smoke = lambda **_k: _smoke(("claude", True, "ok"))  # noqa: E731
            bad_smoke = lambda **_k: _smoke(("claude", False, "auth_error"))  # noqa: E731

            # Seed broader OK slot at T0, then inject older and equal-timestamp covered fail entries.
            fleet_heartbeat.run_fleet_heartbeat(state_file=state, fleet_doctor_fn=broad_ok, runners_smoke_fn=ok_smoke, now_fn=lambda: T0, env=base_env)
            saved = fleet_heartbeat.load_heartbeat_state(state)
            stale_scope = {"repos": ["owner/repo"], "runners_host": "local", "cloud_gate_url": "", "gh_host": "github.com", "offline": False, "skip_smoke": False, "smoke_providers": ["claude"]}
            stale_old = {"status": "fail", "fingerprint": "sha256:old", "failing_checks": ["fleet.runners", "smoke.claude"], "warning_checks": [], "checked_at": (T0 - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"), "scope": stale_scope}
            stale_eq = {**stale_old, "checked_at": T0.strftime("%Y-%m-%dT%H:%M:%SZ")}
            fleet_heartbeat.save_heartbeat_state(state, {**saved, "targets": {**saved["targets"], "local:github.com::staleold": stale_old, "local:github.com::staleeq": stale_eq}})

            # Repeated read-only dry-run checks must stay steady_ok (no repeated recovery notifications).
            dr1 = fleet_heartbeat.run_fleet_heartbeat(state_file=state, dry_run=True, fleet_doctor_fn=broad_ok, runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=1), env=base_env)
            dr2 = fleet_heartbeat.run_fleet_heartbeat(state_file=state, dry_run=True, fleet_doctor_fn=broad_ok, runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=2), env=base_env)
            self.assertEqual((dr1["transition"], dr1["should_notify"], dr1["state_updated"], dr2["transition"], dr2["should_notify"], dr2["state_updated"]), ("steady_ok", False, False, "steady_ok", False, False))

            # Persisting run stays steady_ok and prunes stale covered keys from targets.
            persisted = fleet_heartbeat.run_fleet_heartbeat(state_file=state, fleet_doctor_fn=broad_ok, runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=3), env=base_env)
            targets_after = fleet_heartbeat.load_heartbeat_state(state)["targets"]
            self.assertEqual((persisted["transition"], persisted["should_notify"], persisted["state_updated"], "local:github.com::staleold" in targets_after, "local:github.com::staleeq" in targets_after), ("steady_ok", False, True, False, False))

            # Issue-target check-only (apply=False) repeated runs also ignore stale covered entries.
            posted: list[str] = []
            fleet_heartbeat.run_fleet_heartbeat(state_file=state, github_issue="owner/repo#42", apply=True, fleet_doctor_fn=broad_ok, runners_smoke_fn=ok_smoke, notify_issue_fn=lambda _r, _n, b, **_k: posted.append(b) or None, now_fn=lambda: T0 + timedelta(hours=4), env=base_env)
            cur_iss = fleet_heartbeat.load_heartbeat_state(state)
            fleet_heartbeat.save_heartbeat_state(state, {**cur_iss, "targets": {**cur_iss["targets"], "issue:github.com/owner/repo#42::staleold": stale_old}})
            chk1 = fleet_heartbeat.run_fleet_heartbeat(state_file=state, github_issue="owner/repo#42", apply=False, fleet_doctor_fn=broad_ok, runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=5), env=base_env)
            chk2 = fleet_heartbeat.run_fleet_heartbeat(state_file=state, github_issue="owner/repo#42", apply=False, fleet_doctor_fn=broad_ok, runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=6), env=base_env)
            self.assertEqual((chk1["transition"], chk1["should_notify"], chk2["transition"], chk2["should_notify"], len(posted)), ("steady_ok", False, "steady_ok", False, 0))

            # Narrower skip_smoke=True slot at T0-1h must NOT hide an earlier T0-2h smoke failure once full smoke runs.
            cov_state = Path(tmp) / "cov_scope.json"
            fleet_heartbeat.run_fleet_heartbeat(state_file=cov_state, fleet_doctor_fn=narrow_fail, runners_smoke_fn=bad_smoke, now_fn=lambda: T0 - timedelta(hours=2), env=base_env)
            fleet_heartbeat.run_fleet_heartbeat(state_file=cov_state, skip_smoke=True, fleet_doctor_fn=broad_ok, now_fn=lambda: T0 - timedelta(hours=1), env=base_env)
            full_rec = fleet_heartbeat.run_fleet_heartbeat(state_file=cov_state, fleet_doctor_fn=broad_ok, runners_smoke_fn=ok_smoke, now_fn=lambda: T0, env=base_env)
            self.assertEqual((full_rec["transition"], full_rec["should_notify"], len(fleet_heartbeat.load_heartbeat_state(cov_state)["targets"])), ("recovered", True, 1))

            # Merged non-OK slot (skip_smoke=True carrying forward an older smoke failure) must NOT suppress a covered full-scope failure.
            mrg_state = Path(tmp) / "merged_scope.json"
            broad_fail_runners = lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_FAIL, "down"), repos=("owner/repo", "owner/other"))  # noqa: E731
            narrow_fail_rules = lambda **_k: _doc(DoctorCheck("fleet.agent_rules", STATUS_FAIL, "drift"), repos=("owner/repo",))  # noqa: E731
            broad_skip_rules = lambda **_k: _doc(DoctorCheck("fleet.agent_rules", STATUS_SKIP, "skip"), repos=("owner/repo", "owner/other"))  # noqa: E731
            fleet_heartbeat.run_fleet_heartbeat(state_file=mrg_state, fleet_doctor_fn=broad_ok, runners_smoke_fn=bad_smoke, now_fn=lambda: T0 - timedelta(hours=3), env=base_env)
            fleet_heartbeat.run_fleet_heartbeat(state_file=mrg_state, fleet_doctor_fn=narrow_fail_rules, runners_smoke_fn=ok_smoke, now_fn=lambda: T0 - timedelta(hours=2), env=base_env)
            fleet_heartbeat.run_fleet_heartbeat(state_file=mrg_state, skip_smoke=True, fleet_doctor_fn=broad_fail_runners, now_fn=lambda: T0 - timedelta(hours=1), env=base_env)
            mrg_inc = fleet_heartbeat.run_fleet_heartbeat(state_file=mrg_state, fleet_doctor_fn=broad_skip_rules, runners_smoke_fn=ok_smoke, now_fn=lambda: T0, env=base_env)
            self.assertEqual((mrg_inc["transition"], mrg_inc["should_notify"]), ("incomplete", False))

            # Legacy-slot (pre-GH_HOST key) newer OK entry also suppresses stale covered entries on read-only runs.
            mig_state = Path(tmp) / "mig.json"
            broad_scope = {**stale_scope, "repos": ["owner/repo", "owner/other"]}
            fleet_heartbeat.save_heartbeat_state(mig_state, {"schema_version": fleet_heartbeat.SCHEMA_VERSION, "status": "ok", "fingerprint": "ok", "checked_at": T0.strftime("%Y-%m-%dT%H:%M:%SZ"), "targets": {"local::legacybroad": {"status": "ok", "fingerprint": "ok", "failing_checks": [], "warning_checks": [], "checked_at": T0.strftime("%Y-%m-%dT%H:%M:%SZ"), "scope": broad_scope}, "local::staleold": stale_old}})
            mig_dr = fleet_heartbeat.run_fleet_heartbeat(state_file=mig_state, dry_run=True, fleet_doctor_fn=broad_ok, runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=1), env=base_env)
            self.assertEqual((mig_dr["transition"], mig_dr["should_notify"]), ("steady_ok", False))

    def test_worker_host_precedence_skip_worker_scope_and_launchd_plist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, cfg = Path(tmp), Path(tmp) / "fleet.json"
            cfg.write_text(json.dumps({"repos": ["owner/repo"], "worker_host": "cfg-worker.local"}), encoding="utf-8")
            seen_calls: list[dict[str, object]] = []
            ok_smoke = lambda **_k: _smoke(("claude", True, "ok"))  # noqa: E731

            def _capture_doc(checks: tuple[DoctorCheck, ...]):
                def _fn(**kw: object) -> doctor_fleet.FleetReport:
                    seen_calls.append(dict(kw))
                    return _doc(*checks)
                return _fn

            # Precedence: --worker-host > CODE_MOWER_FLEET_WORKER_HOST > fleet.json:worker_host; --skip-worker skips env/config.
            fleet_heartbeat.run_fleet_heartbeat(state_file=root / "s1.json", fleet_config=cfg, fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.worker_online", STATUS_PASS, "ok"),)), runners_smoke_fn=ok_smoke, now_fn=lambda: T0, env={})
            fleet_heartbeat.run_fleet_heartbeat(state_file=root / "s2.json", fleet_config=cfg, fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.worker_online", STATUS_PASS, "ok"),)), runners_smoke_fn=ok_smoke, now_fn=lambda: T0, env={"CODE_MOWER_FLEET_WORKER_HOST": "env-worker.local"})
            fleet_heartbeat.run_fleet_heartbeat(state_file=root / "s3.json", fleet_config=cfg, worker_host="cli-worker.local", fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.worker_online", STATUS_PASS, "ok"),)), runners_smoke_fn=ok_smoke, now_fn=lambda: T0, env={"CODE_MOWER_FLEET_WORKER_HOST": "env-worker.local"})
            fleet_heartbeat.run_fleet_heartbeat(state_file=root / "s4.json", fleet_config=cfg, skip_worker=True, fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.worker_online", STATUS_SKIP, "skip"),)), runners_smoke_fn=ok_smoke, now_fn=lambda: T0, env={"CODE_MOWER_FLEET_WORKER_HOST": "env-worker.local"})
            self.assertEqual([(c["worker_host"], c["skip_worker"]) for c in seen_calls], [("cfg-worker.local", False), ("env-worker.local", False), ("cli-worker.local", False), (None, True)])

            # Fail closed on conflicting flags or invalid hosts without echoing raw secrets.
            for bad_fn in (
                lambda: fleet_heartbeat.run_fleet_heartbeat(state_file=root / "x.json", worker_host="mac.local", skip_worker=True, fleet_doctor_fn=_capture_doc(()), env={}),
                lambda: fleet_heartbeat.run_fleet_heartbeat(state_file=root / "x.json", worker_host="   ", fleet_doctor_fn=_capture_doc(()), env={}),
                lambda: fleet_heartbeat.run_fleet_heartbeat(state_file=root / "x.json", fleet_doctor_fn=_capture_doc(()), env={"CODE_MOWER_FLEET_WORKER_HOST": "s3cr3t bad host!"}),
                lambda: fleet_heartbeat.render_launchd_plist(worker_host="mac.local", skip_worker=True),
                lambda: fleet_heartbeat.render_launchd_plist(env={"CODE_MOWER_FLEET_WORKER_HOST": "s3cr3t bad host!"}),
            ):
                with self.assertRaises(ValueError) as ctx:
                    bad_fn()
                self.assertNotIn("s3cr3t", str(ctx.exception))
            with redirect_stderr(ebuf := io.StringIO()):
                self.assertEqual(fleet_heartbeat.main(["--worker-host", "mac.local", "--skip-worker"]), 1)
            self.assertIn("--skip-worker cannot be combined with --worker-host", ebuf.getvalue())

            # Launchd plist threads --worker-host, --skip-worker, and CODE_MOWER_FLEET_WORKER_HOST (omitting overridden/skipped env vars).
            plist_env_wh = plistlib.loads(fleet_heartbeat.render_launchd_plist(program=["/opt/bin/code-mower"], log_dir=root, env={"PATH": "/usr/bin:/bin", "CODE_MOWER_FLEET_WORKER_HOST": "env-worker.local"}).encode("utf-8"))
            self.assertEqual(plist_env_wh["EnvironmentVariables"]["CODE_MOWER_FLEET_WORKER_HOST"], "env-worker.local")
            plist_wh = plistlib.loads(fleet_heartbeat.render_launchd_plist(program=["/opt/bin/code-mower"], worker_host="mac-mini.local", log_dir=root, env={"PATH": "/usr/bin:/bin", "CODE_MOWER_FLEET_WORKER_HOST": "s3cr3t bad host!"}).encode("utf-8"))
            self.assertIn("--worker-host", plist_wh["ProgramArguments"])
            self.assertEqual(plist_wh["ProgramArguments"][plist_wh["ProgramArguments"].index("--worker-host") + 1], "mac-mini.local")
            self.assertNotIn("CODE_MOWER_FLEET_WORKER_HOST", plist_wh["EnvironmentVariables"])
            plist_sw = plistlib.loads(fleet_heartbeat.render_launchd_plist(program=["/opt/bin/code-mower"], skip_worker=True, log_dir=root, env={"PATH": "/usr/bin:/bin", "CODE_MOWER_FLEET_WORKER_HOST": "s3cr3t bad host!"}).encode("utf-8"))
            self.assertIn("--skip-worker", plist_sw["ProgramArguments"])
            self.assertNotIn("--worker-host", plist_sw["ProgramArguments"])
            self.assertNotIn("CODE_MOWER_FLEET_WORKER_HOST", plist_sw["EnvironmentVariables"])
            plist_sw_ok = plistlib.loads(fleet_heartbeat.render_launchd_plist(program=["/opt/bin/code-mower"], skip_worker=True, log_dir=root, env={"PATH": "/usr/bin:/bin", "CODE_MOWER_FLEET_WORKER_HOST": "env-worker.local"}).encode("utf-8"))
            self.assertEqual(plist_sw_ok["EnvironmentVariables"]["CODE_MOWER_FLEET_WORKER_HOST"], "env-worker.local")

            # Scope isolation across worker hosts, no false recovery under --skip-worker / --skip-smoke / --offline, and backwards-compat with legacy state files.
            wstate = root / "worker_scope.json"
            fail_wh = _capture_doc((DoctorCheck("fleet.worker_host", STATUS_FAIL, "down"), DoctorCheck("fleet.worker_smoke", STATUS_FAIL, "bad")))
            ok_doc = _capture_doc((DoctorCheck("fleet.worker_host", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_smoke", STATUS_PASS, "ok")))
            deg = fleet_heartbeat.run_fleet_heartbeat(state_file=wstate, fleet_config=cfg, fleet_doctor_fn=fail_wh, runners_smoke_fn=ok_smoke, now_fn=lambda: T0, env={})
            other_host = fleet_heartbeat.run_fleet_heartbeat(state_file=wstate, worker_host="other-worker.local", fleet_doctor_fn=ok_doc, runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=1), env={}, home=root)
            inc_sw = fleet_heartbeat.run_fleet_heartbeat(state_file=wstate, fleet_config=cfg, skip_worker=True, fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.worker_online", STATUS_SKIP, "skip"), DoctorCheck("fleet.worker_version", STATUS_SKIP, "skip"))), runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=1), env={})
            inc_off = fleet_heartbeat.run_fleet_heartbeat(state_file=wstate, fleet_config=cfg, offline=True, fleet_doctor_fn=ok_doc, now_fn=lambda: T0 + timedelta(hours=1), env={})
            inc_smk = fleet_heartbeat.run_fleet_heartbeat(state_file=wstate, fleet_config=cfg, skip_smoke=True, fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.worker_host", STATUS_PASS, "ok"),)), now_fn=lambda: T0 + timedelta(hours=1), env={})
            inc_missing_smk = fleet_heartbeat.run_fleet_heartbeat(state_file=wstate, fleet_config=cfg, fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.worker_host", STATUS_PASS, "ok"),)), runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=1), env={})
            rec = fleet_heartbeat.run_fleet_heartbeat(state_file=wstate, fleet_config=cfg, fleet_doctor_fn=ok_doc, runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=2), env={})
            self.assertEqual((deg["transition"], other_host["transition"], inc_sw["transition"], inc_off["transition"], inc_smk["transition"], inc_missing_smk["transition"], rec["transition"]), ("degraded", "initial_ok", "incomplete", "incomplete", "incomplete", "incomplete", "recovered"))

            # Direct worker failures do not falsely recover without passing fleet.worker_host; Cloud Gate pool failures stay carried forward while /readyz is down and recover once /readyz and pool checks pass; removing a redundant worker_host recovers cleanly; offline local run does not clear worker_version drift.
            lstate = root / "local_worker_scope.json"
            fleet_heartbeat.run_fleet_heartbeat(state_file=lstate, worker_host="local", cloud_gate_url="https://gate.example.com", fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_host", STATUS_FAIL, "drifted"))), runners_smoke_fn=ok_smoke, now_fn=lambda: T0, env={}, home=root)
            no_direct = fleet_heartbeat.run_fleet_heartbeat(state_file=lstate, cloud_gate_url="https://gate.example.com", fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "pool ok"))), runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=1), env={}, home=root)
            self.assertEqual((no_direct["transition"], no_direct["should_notify"]), ("incomplete", False))
            pstate = root / "pool_worker_scope.json"
            fleet_heartbeat.run_fleet_heartbeat(state_file=pstate, worker_host="local", cloud_gate_url="https://gate.example.com", fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_FAIL, "0 workers", detail={"source": "readyz"}))), runners_smoke_fn=ok_smoke, now_fn=lambda: T0, env={}, home=root)
            direct_while_readyz_down = fleet_heartbeat.run_fleet_heartbeat(state_file=pstate, worker_host="local", cloud_gate_url="https://gate.example.com", fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.cloud_gate.readyz", STATUS_FAIL, "503"), DoctorCheck("fleet.worker_online", STATUS_PASS, "local ok", detail={"source": "service_status"}))), runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=1), env={}, home=root)
            direct_no_pool_200 = fleet_heartbeat.run_fleet_heartbeat(state_file=pstate, worker_host="local", cloud_gate_url="https://gate.example.com", fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "local ok", detail={"source": "service_status"}))), runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=2), env={}, home=root)
            pool_rec = fleet_heartbeat.run_fleet_heartbeat(state_file=pstate, worker_host="local", cloud_gate_url="https://gate.example.com", fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "pool ok", detail={"source": "readyz"}), DoctorCheck("fleet.worker_host", STATUS_PASS, "local ok", detail={"source": "service_status"}))), runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=3), env={}, home=root)
            self.assertEqual((direct_while_readyz_down["transition"], direct_while_readyz_down["failing_checks"], direct_no_pool_200["transition"], pool_rec["transition"]), ("changed", ["fleet.cloud_gate.readyz", "fleet.worker_online"], "incomplete", "recovered"))
            # Legacy v0 single-entry failing state file (no "targets" and no "skip_worker") is preserved when --skip-worker runs.
            v0_path = root / "legacy_v0_fail.json"
            v0_scope = {"repos": ["owner/repo"], "runners_host": "local", "cloud_gate_url": "", "gh_host": "github.com", "offline": False, "skip_smoke": False, "smoke_providers": ["claude"]}
            fleet_heartbeat.save_heartbeat_state(v0_path, {"schema_version": fleet_heartbeat.SCHEMA_VERSION, "status": "fail", "fingerprint": "sha256:old", "failing_checks": ["fleet.worker_online"], "warning_checks": [], "checked_at": T0.strftime("%Y-%m-%dT%H:%M:%SZ"), "scope": v0_scope})
            v0_skip = fleet_heartbeat.run_fleet_heartbeat(state_file=v0_path, skip_worker=True, fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.worker_online", STATUS_SKIP, "skip"),)), runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=1), env={}, home=root)
            self.assertEqual((v0_skip["transition"], v0_skip["state_updated"], fleet_heartbeat.load_heartbeat_state(v0_path)["status"]), ("incomplete", False, "fail"))
            # Healthy pool alone cannot clear a prior direct worker failure without passing fleet.worker_host; merging legacy state preserves unknown provenance; --skip-worker on remote worker skips unrelated local OAuth failures.
            dstate = root / "direct_vs_pool.json"
            fleet_heartbeat.run_fleet_heartbeat(state_file=dstate, cloud_gate_url="https://gate.example.com", fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.cloud_gate.readyz", STATUS_FAIL, "503"), DoctorCheck("fleet.worker_online", STATUS_FAIL, "down", detail={"source": "service_status"}))), runners_smoke_fn=ok_smoke, now_fn=lambda: T0, env={}, home=root)
            pool_only = fleet_heartbeat.run_fleet_heartbeat(state_file=dstate, cloud_gate_url="https://gate.example.com", fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "pool ok", detail={"source": "readyz"}))), runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=1), env={}, home=root)
            both_ok = fleet_heartbeat.run_fleet_heartbeat(state_file=dstate, cloud_gate_url="https://gate.example.com", fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "pool ok", detail={"source": "readyz"}), DoctorCheck("fleet.worker_host", STATUS_PASS, "direct ok", detail={"source": "service_status"}))), runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=2), env={}, home=root)
            self.assertEqual((pool_only["transition"], both_ok["transition"]), ("incomplete", "recovered"))
            m_leg = fleet_heartbeat._merge_scope({"offline": False, "skip_smoke": False, "skip_worker": False, "smoke_providers": [], "worker_probe_modes": ["direct"], "worker_failed_modes": []}, {"offline": False, "skip_smoke": False, "smoke_providers": [], "cloud_gate_url": "https://gate.example.com"})
            self.assertNotIn("worker_failed_modes", m_leg)
            m_both = fleet_heartbeat._merge_scope({"offline": False, "skip_smoke": False, "skip_worker": False, "smoke_providers": [], "worker_probe_modes": ["pool"], "worker_failed_modes": ["pool"]}, {"offline": False, "skip_smoke": False, "skip_worker": False, "smoke_providers": [], "worker_probe_modes": ["direct"], "worker_failed_modes": ["direct"]})
            self.assertEqual(m_both["worker_failed_modes"], ["direct", "pool"])
            self.assertTrue(fleet_heartbeat._is_unverified("fleet.worker_online", {"cloud_gate_url": "https://gate.example.com", "offline": False, "skip_smoke": False, "skip_worker": False, "smoke_providers": [], "worker_probe_modes": ["pool"], "worker_failed_modes": []}, {"cloud_gate_url": "", "offline": False, "skip_smoke": False, "smoke_providers": []}, set(), {"fleet.cloud_gate.readyz", "fleet.worker_online"}, {"fleet.worker_online"}, set()))
            oauth_rep = doctor_fleet.run_fleet_doctor(fleet_repos=[], fleet_config=cfg, skip_worker=True, offline=True, target_version="3.4.0", rules_check_fn=lambda: ({"drifted_count": 0, "results": []}, 0), env={"HOME": str(root), "CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT": "2020-01-01"}, home=root)
            self.assertEqual({c.name: c.status for c in oauth_rep.checks}["fleet.claude_oauth_expiry"], STATUS_SKIP)
            rstate = root / "redundant_wh_scope.json"
            fleet_heartbeat.run_fleet_heartbeat(state_file=rstate, runners_host="mac.local", worker_host="mac.local", fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.worker_online", STATUS_FAIL, "down"),)), runners_smoke_fn=ok_smoke, now_fn=lambda: T0, env={}, home=root)
            red_rec = fleet_heartbeat.run_fleet_heartbeat(state_file=rstate, runners_host="mac.local", fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.worker_online", STATUS_PASS, "ok"),)), runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=1), env={}, home=root)
            self.assertEqual((red_rec["transition"], red_rec["should_notify"]), ("recovered", True))
            vstate = root / "local_ver_scope.json"
            fleet_heartbeat.run_fleet_heartbeat(state_file=vstate, worker_host="local", fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.worker_version", STATUS_FAIL, "drift"),)), runners_smoke_fn=ok_smoke, now_fn=lambda: T0, env={}, home=root)
            off_ver = fleet_heartbeat.run_fleet_heartbeat(state_file=vstate, worker_host="local", offline=True, fleet_doctor_fn=_capture_doc((DoctorCheck("fleet.worker_version", STATUS_PASS, "local match"),)), now_fn=lambda: T0 + timedelta(hours=1), env={}, home=root)
            self.assertEqual((off_ver["transition"], off_ver["should_notify"]), ("incomplete", False))

            # Existing state files without worker_host/skip_worker keys load and match the same slot cleanly.
            leg_path = root / "legacy_state.json"
            leg_scope = {"repos": ["owner/repo"], "runners_host": "local", "cloud_gate_url": "", "gh_host": "github.com", "offline": False, "skip_smoke": False, "smoke_providers": ["claude"]}
            leg_hash = fleet_heartbeat.hashlib.sha256(json.dumps([["owner/repo"], "local", "", "github.com"], separators=(",", ":")).encode("utf-8")).hexdigest()[:16]
            leg_entry = {"status": "ok", "fingerprint": "ok", "failing_checks": [], "warning_checks": [], "checked_at": T0.strftime("%Y-%m-%dT%H:%M:%SZ"), "scope": leg_scope}
            fleet_heartbeat.save_heartbeat_state(leg_path, {"schema_version": fleet_heartbeat.SCHEMA_VERSION, **leg_entry, "targets": {f"local:github.com::{leg_hash}": leg_entry}})
            leg_next = fleet_heartbeat.run_fleet_heartbeat(state_file=leg_path, fleet_doctor_fn=ok_doc, runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=1), env={}, home=root)
            self.assertEqual((leg_next["transition"], list(fleet_heartbeat.load_heartbeat_state(leg_path)["targets"])), ("steady_ok", [f"local:github.com::{leg_hash}"]))
            self.assertFalse(fleet_heartbeat._valid_scope({"worker_host": 123}))
            self.assertFalse(fleet_heartbeat._valid_scope({"skip_worker": "yes"}))
            self.assertFalse(fleet_heartbeat._valid_scope({"worker_failed_checks": "bad"}))
            self.assertFalse(fleet_heartbeat._valid_scope({"worker_failed_checks": {"fleet.worker_online": "pool"}}))
            self.assertFalse(fleet_heartbeat._valid_scope({"worker_failed_modes": ["bogus"]}))
            self.assertFalse(fleet_heartbeat._valid_scope({"worker_probe_modes": ["bogus"]}))
            self.assertFalse(fleet_heartbeat._valid_scope({"worker_failed_checks": {"fleet.worker_online": ["bogus"]}}))

    def test_worker_failure_mode_recovery_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gate = "https://gate.example.com"
            ok_smoke = lambda **_k: _smoke(("claude", True, "ok"))  # noqa: E731
            doc = lambda *checks, repos=("owner/repo",): (lambda **_k: _doc(*checks, repos=repos))  # noqa: E731
            run = lambda path, fn, hrs, **kw: fleet_heartbeat.run_fleet_heartbeat(state_file=path, cloud_gate_url=gate, fleet_doctor_fn=fn, runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=hrs), env={}, home=root, **kw)  # noqa: E731

            # 1. Legacy worker failures with cloud_gate_url: direct-fallback failures (readyz failing or offline) cannot falsely recover from pool health alone,
            #    while normal gate+pool legacy failures still recover from pool health without requiring --worker-host.
            leg_direct_path, leg_pool_path = root / "legacy_gate_direct.json", root / "legacy_gate_pool.json"
            leg_scope = {"repos": ["owner/repo"], "runners_host": "local", "cloud_gate_url": gate, "gh_host": "github.com", "offline": False, "skip_smoke": False, "smoke_providers": ["claude"]}
            leg_hash = fleet_heartbeat.hashlib.sha256(json.dumps([["owner/repo"], "local", gate, "github.com"], separators=(",", ":")).encode("utf-8")).hexdigest()[:16]
            leg_direct_entry = {"status": "fail", "fingerprint": "sha256:legdir", "failing_checks": ["fleet.cloud_gate.readyz", "fleet.worker_online"], "warning_checks": [], "checked_at": T0.strftime("%Y-%m-%dT%H:%M:%SZ"), "scope": leg_scope}
            leg_pool_entry = {"status": "fail", "fingerprint": "sha256:legpool", "failing_checks": ["fleet.worker_online"], "warning_checks": [], "checked_at": T0.strftime("%Y-%m-%dT%H:%M:%SZ"), "scope": leg_scope}
            fleet_heartbeat.save_heartbeat_state(leg_direct_path, {"schema_version": fleet_heartbeat.SCHEMA_VERSION, **leg_direct_entry, "targets": {f"local:github.com::{leg_hash}": leg_direct_entry}})
            fleet_heartbeat.save_heartbeat_state(leg_pool_path, {"schema_version": fleet_heartbeat.SCHEMA_VERSION, **leg_pool_entry, "targets": {f"local:github.com::{leg_hash}": leg_pool_entry}})
            leg_dir_pool_only = run(leg_direct_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "pool ok", detail={"source": "readyz"})), 1)
            leg_dir_direct_only = run(leg_direct_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "direct ok", detail={"source": "service_status"})), 1)
            leg_dir_both = run(leg_direct_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "pool ok", detail={"source": "readyz"}), DoctorCheck("fleet.worker_host", STATUS_PASS, "direct ok", detail={"source": "service_status"})), 2)
            leg_pool_direct_only = run(leg_pool_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "direct ok", detail={"source": "service_status"})), 1)
            leg_pool_rec = run(leg_pool_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "pool ok", detail={"source": "readyz"})), 2)
            self.assertEqual((leg_dir_pool_only["transition"], leg_dir_pool_only["state_updated"], leg_dir_direct_only["transition"], leg_dir_both["transition"], leg_pool_direct_only["transition"], leg_pool_rec["transition"]), ("incomplete", False, "incomplete", "recovered", "incomplete", "recovered"))
            self.assertTrue(fleet_heartbeat._is_covered_entry_fresh(leg_direct_entry, [{"status": "ok", "checked_at": (T0 + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"), "scope": {**leg_scope, "worker_probe_modes": ["pool"]}}]))
            self.assertFalse(fleet_heartbeat._is_covered_entry_fresh(leg_direct_entry, [{"status": "ok", "checked_at": (T0 + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"), "scope": leg_scope}]))

            # 2. Direct fleet.worker_host failure recovers when the pool disappears and both direct service_status checks pass (but not on partial/offline checks or broad pool-only runs).
            wh_path = root / "worker_host_pool_gone.json"
            run(wh_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "pool ok", detail={"source": "readyz"}), DoctorCheck("fleet.worker_version", STATUS_PASS, "pool ok", detail={"source": "readyz"}), DoctorCheck("fleet.worker_host", STATUS_FAIL, "drifted", detail={"source": "service_status"})), 0, worker_host="local")
            partial_direct = run(wh_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "direct ok", detail={"source": "service_status"})), 1, worker_host="local")
            offline_direct = run(wh_path, doc(DoctorCheck("fleet.worker_online", STATUS_PASS, "direct ok", detail={"source": "service_status"}), DoctorCheck("fleet.worker_version", STATUS_PASS, "direct ok", detail={"source": "service_status"})), 1, worker_host="local", offline=True)
            full_direct_rec = run(wh_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "direct ok", detail={"source": "service_status"}), DoctorCheck("fleet.worker_version", STATUS_PASS, "direct ok", detail={"source": "service_status"})), 2, worker_host="local")
            self.assertEqual((partial_direct["transition"], offline_direct["transition"], full_direct_rec["transition"]), ("incomplete", "incomplete", "recovered"))
            wh_503 = root / "worker_host_503.json"
            run(wh_503, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_host", STATUS_FAIL, "down", detail={"source": "service_status"})), 0, worker_host="local")
            cleared_while_503 = run(wh_503, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_FAIL, "503"), DoctorCheck("fleet.worker_online", STATUS_PASS, "direct ok", detail={"source": "service_status"}), DoctorCheck("fleet.worker_version", STATUS_PASS, "direct ok", detail={"source": "service_status"})), 1, worker_host="local")
            pool_back = run(wh_503, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "pool ok", detail={"source": "readyz"}), DoctorCheck("fleet.worker_version", STATUS_PASS, "pool ok", detail={"source": "readyz"})), 2)
            self.assertEqual((cleared_while_503["transition"], cleared_while_503["failing_checks"], pool_back["transition"]), ("changed", ["fleet.cloud_gate.readyz"], "recovered"))
            cov_wh = root / "covered_worker_host.json"
            run(cov_wh, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_host", STATUS_FAIL, "down", detail={"source": "service_status"}), DoctorCheck("fleet.runners", STATUS_FAIL, "down"), repos=("owner/repo",)), 0, worker_host="local")
            run(cov_wh, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.runners", STATUS_PASS, "ok"), DoctorCheck("fleet.repo.owner/other.pin", STATUS_FAIL, "drift"), repos=("owner/repo", "owner/other")), 1)
            broad_repeat = run(cov_wh, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.runners", STATUS_PASS, "ok"), DoctorCheck("fleet.repo.owner/other.pin", STATUS_FAIL, "drift"), repos=("owner/repo", "owner/other")), 2)
            targets_before_direct = fleet_heartbeat.load_heartbeat_state(cov_wh)["targets"]
            narrow_kept = next(v for v in targets_before_direct.values() if v["scope"]["repos"] == ["owner/repo"])
            broad_pool_only = run(cov_wh, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.runners", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "1 worker", detail={"source": "readyz"}), repos=("owner/repo", "owner/other")), 3)
            run(cov_wh, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.runners", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_host", STATUS_PASS, "ok", detail={"source": "service_status"}), repos=("owner/repo",)), 4, worker_host="local")
            broad_after_narrow_rec = run(cov_wh, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.runners", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "1 worker", detail={"source": "readyz"}), repos=("owner/repo", "owner/other")), 5)
            self.assertEqual((broad_repeat["transition"], len(targets_before_direct), narrow_kept["failing_checks"], broad_pool_only["transition"], broad_after_narrow_rec["transition"]), ("steady_unhealthy", 2, ["fleet.worker_host"], "incomplete", "recovered"))

            # 3a. Per-check failure modes stay isolated: pool failure on worker_online + direct failure on worker_version recover independently.
            split_path = root / "split_modes.json"
            run(split_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_FAIL, "0 workers", detail={"source": "readyz"}), DoctorCheck("fleet.worker_version", STATUS_PASS, "ok", detail={"source": "readyz"})), 0)
            both_step = run(split_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_FAIL, "503"), DoctorCheck("fleet.worker_online", STATUS_PASS, "local ok", detail={"source": "service_status"}), DoctorCheck("fleet.worker_version", STATUS_FAIL, "drift", detail={"source": "service_status"})), 1)
            ver_fixed = run(split_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_FAIL, "503"), DoctorCheck("fleet.worker_online", STATUS_PASS, "local ok", detail={"source": "service_status"}), DoctorCheck("fleet.worker_version", STATUS_PASS, "aligned", detail={"source": "service_status"})), 2)
            pool_fixed = run(split_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "1 worker", detail={"source": "readyz"}), DoctorCheck("fleet.worker_version", STATUS_PASS, "aligned", detail={"source": "readyz"})), 3)
            self.assertEqual((both_step["failing_checks"], ver_fixed["failing_checks"], pool_fixed["transition"]), (["fleet.cloud_gate.readyz", "fleet.worker_online", "fleet.worker_version"], ["fleet.cloud_gate.readyz", "fleet.worker_online"], "recovered"))

            # 3b. Same check failing in pool then direct prunes direct once direct passes, allowing subsequent pool recovery without --worker-host.
            prune_path = root / "prune_modes.json"
            run(prune_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_FAIL, "0 workers", detail={"source": "readyz"})), 0)
            run(prune_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_FAIL, "503"), DoctorCheck("fleet.worker_online", STATUS_FAIL, "down", detail={"source": "service_status"})), 1)
            run(prune_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_FAIL, "503"), DoctorCheck("fleet.worker_online", STATUS_PASS, "up", detail={"source": "service_status"})), 2)
            pruned_scope = fleet_heartbeat.load_heartbeat_state(prune_path)["scope"]
            rec_after_prune = run(prune_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "1 worker", detail={"source": "readyz"})), 3)
            self.assertEqual((pruned_scope["worker_failed_checks"], pruned_scope["worker_failed_modes"], rec_after_prune["transition"]), ({"fleet.worker_online": ["pool"]}, ["pool"], "recovered"))

            # 3c. Unrelated unverified check (skip_smoke) does not pin an already-recovered worker failure mode in saved state.
            unrel_path = root / "unrelated_carry.json"
            fleet_heartbeat.run_fleet_heartbeat(state_file=unrel_path, cloud_gate_url=gate, fleet_doctor_fn=doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_FAIL, "0 workers", detail={"source": "readyz"})), runners_smoke_fn=lambda **_k: _smoke(("claude", False, "auth_error")), now_fn=lambda: T0, env={}, home=root)
            fleet_heartbeat.run_fleet_heartbeat(state_file=unrel_path, cloud_gate_url=gate, skip_smoke=True, fleet_doctor_fn=doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "1 worker", detail={"source": "readyz"}), DoctorCheck("fleet.runners", STATUS_FAIL, "down")), now_fn=lambda: T0 + timedelta(hours=1), env={}, home=root)
            unrel_scope = fleet_heartbeat.load_heartbeat_state(unrel_path)["scope"]
            self.assertEqual((unrel_scope["worker_failed_checks"], unrel_scope["worker_failed_modes"]), ({}, []))

            # 4a. Retained narrow slots preserve checks that are still failing/warning in a broad run (#1606).
            keep_fail_path = root / "retained_still_failing.json"
            run(keep_fail_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_host", STATUS_FAIL, "down", detail={"source": "service_status"}), DoctorCheck("fleet.runners", STATUS_FAIL, "down"), DoctorCheck("fleet.agent_rules", STATUS_WARN, "drift"), repos=("owner/repo",)), 0, worker_host="local")
            run(keep_fail_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "1 worker", detail={"source": "readyz"}), DoctorCheck("fleet.runners", STATUS_FAIL, "still down"), DoctorCheck("fleet.agent_rules", STATUS_WARN, "still drift"), repos=("owner/repo", "owner/other")), 1)
            retained_slot = next(v for v in fleet_heartbeat.load_heartbeat_state(keep_fail_path)["targets"].values() if v["scope"]["repos"] == ["owner/repo"])
            narrow_skip_runners = run(keep_fail_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_host", STATUS_PASS, "ok", detail={"source": "service_status"}), DoctorCheck("fleet.runners", STATUS_SKIP, "skip"), DoctorCheck("fleet.agent_rules", STATUS_PASS, "ok"), repos=("owner/repo",)), 2, worker_host="local")
            self.assertEqual((retained_slot["failing_checks"], retained_slot["warning_checks"], narrow_skip_runners["transition"], narrow_skip_runners["should_notify"]), (["fleet.runners", "fleet.worker_host"], ["fleet.agent_rules"], "incomplete", False))

            # 4b. Partial broad runs (skip_worker / skip_smoke / narrower providers / partial direct probe) never falsely announce worker recovery (#1606).
            part_broad_path = root / "partial_broad_recovery.json"
            run(part_broad_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_host", STATUS_FAIL, "down", detail={"source": "service_status"}), repos=("owner/repo",)), 0, worker_host="local")
            run(part_broad_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "1 worker", detail={"source": "readyz"}), DoctorCheck("fleet.repo.owner/other.pin", STATUS_FAIL, "drift"), repos=("owner/repo", "owner/other")), 1)
            pb_skip_w = run(part_broad_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.repo.owner/other.pin", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_SKIP, "skip"), repos=("owner/repo", "owner/other")), 2, skip_worker=True)
            pb_skip_s = run(part_broad_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "1 worker", detail={"source": "readyz"}), DoctorCheck("fleet.repo.owner/other.pin", STATUS_PASS, "ok"), repos=("owner/repo", "owner/other")), 3, skip_smoke=True)
            pb_codex = fleet_heartbeat.run_fleet_heartbeat(state_file=part_broad_path, cloud_gate_url=gate, providers="codex", fleet_doctor_fn=doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "1 worker", detail={"source": "readyz"}), DoctorCheck("fleet.repo.owner/other.pin", STATUS_PASS, "ok"), repos=("owner/repo", "owner/other")), runners_smoke_fn=lambda **_k: _smoke(("codex", True, "ok")), now_fn=lambda: T0 + timedelta(hours=4), env={}, home=root)
            self.assertEqual((pb_skip_w["transition"], pb_skip_w["should_notify"], pb_skip_s["transition"], pb_skip_s["should_notify"], pb_codex["transition"], pb_codex["should_notify"]), ("incomplete", False, "incomplete", False, "incomplete", False))
            # Partial direct broad run (worker_online only, without worker_version/worker_host) does not mark direct mode verified or falsely clear narrow worker_host failure.
            part_dir_path = root / "partial_direct_broad.json"
            run(part_dir_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_host", STATUS_FAIL, "down", detail={"source": "service_status"}), repos=("owner/repo",)), 0, worker_host="local")
            run(part_dir_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "direct ok", detail={"source": "service_status"}), DoctorCheck("fleet.repo.owner/other.pin", STATUS_FAIL, "drift"), repos=("owner/repo", "owner/other")), 1, worker_host="local")
            after_part_dir = run(part_dir_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "1 worker", detail={"source": "readyz"}), DoctorCheck("fleet.repo.owner/other.pin", STATUS_PASS, "ok"), repos=("owner/repo", "owner/other")), 2)
            self.assertEqual((after_part_dir["transition"], after_part_dir["should_notify"]), ("incomplete", False))
            # Partial unhealthy broad run keeps unresolved narrow worker failure visible; partial broad run recovers when every failed narrow check passes; repeated worker failures do not duplicate recovery notifications.
            part_unhealthy = run(part_broad_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.repo.owner/other.pin", STATUS_FAIL, "drift"), repos=("owner/repo", "owner/other")), 5, skip_smoke=True)
            self.assertEqual((part_unhealthy["transition"], part_unhealthy["failing_checks"], part_unhealthy["should_notify"]), ("steady_unhealthy", ["fleet.repo.owner/other.pin", "fleet.worker_host"], False))
            part_rec_path = root / "partial_broad_reverified_recovery.json"
            run(part_rec_path, doc(DoctorCheck("fleet.runners", STATUS_FAIL, "down"), repos=("owner/repo",)), 0)
            part_rec = run(part_rec_path, doc(DoctorCheck("fleet.runners", STATUS_PASS, "ok"), repos=("owner/repo", "owner/other")), 1, skip_smoke=True)
            self.assertEqual((part_rec["transition"], part_rec["should_notify"], len(fleet_heartbeat.load_heartbeat_state(part_rec_path)["targets"])), ("recovered", True, 1))
            part_wh_rec_path = root / "partial_broad_worker_host_rec.json"
            run(part_wh_rec_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_host", STATUS_FAIL, "down", detail={"source": "service_status"}), repos=("owner/repo",)), 0, worker_host="local")
            part_wh_rec = run(part_wh_rec_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "ok", detail={"source": "service_status"}), DoctorCheck("fleet.worker_version", STATUS_PASS, "ok", detail={"source": "service_status"}), repos=("owner/repo", "owner/other")), 1, worker_host="local", skip_smoke=True)
            self.assertEqual((part_wh_rec["transition"], part_wh_rec["should_notify"], len(fleet_heartbeat.load_heartbeat_state(part_wh_rec_path)["targets"])), ("recovered", True, 1))
            # Repeated partial unhealthy broad runs stay steady_unhealthy without re-notifying.
            rep_part_path = root / "repeat_partial_unhealthy.json"
            run(rep_part_path, doc(DoctorCheck("fleet.agent_rules", STATUS_FAIL, "drift"), repos=("owner/repo",)), 0)
            rp1 = run(rep_part_path, doc(DoctorCheck("fleet.runners", STATUS_FAIL, "down"), repos=("owner/repo", "owner/other")), 1, skip_smoke=True)
            rp2 = run(rep_part_path, doc(DoctorCheck("fleet.runners", STATUS_FAIL, "down"), repos=("owner/repo", "owner/other")), 2, skip_smoke=True)
            self.assertEqual((rp1["transition"], rp1["should_notify"], rp2["transition"], rp2["should_notify"], rp2["failing_checks"]), ("changed", True, "steady_unhealthy", False, ["fleet.agent_rules", "fleet.runners"]))
            # Resolved fail-only config failure clears cleanly on a partial broad run; repeated worker failure kept in retained narrow slot prevents premature narrow recovery.
            cfg_rec_path = root / "partial_broad_config_rec.json"
            run(cfg_rec_path, doc(DoctorCheck("fleet.config", STATUS_FAIL, "invalid"), repos=("owner/repo",)), 0)
            cfg_rec = run(cfg_rec_path, doc(DoctorCheck("fleet.runners", STATUS_PASS, "ok"), repos=("owner/repo", "owner/other")), 1, skip_smoke=True)
            self.assertEqual((cfg_rec["transition"], cfg_rec["should_notify"], len(fleet_heartbeat.load_heartbeat_state(cfg_rec_path)["targets"])), ("recovered", True, 1))
            rep_w_path = root / "repeated_worker_fail.json"
            run(rep_w_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_FAIL, "0 workers", detail={"source": "readyz"}), DoctorCheck("fleet.worker_host", STATUS_FAIL, "down", detail={"source": "service_status"}), repos=("owner/repo",)), 0, worker_host="local")
            run(rep_w_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_FAIL, "0 workers", detail={"source": "readyz"}), repos=("owner/repo", "owner/other")), 1)
            rep_narrow_kept = next(v for v in fleet_heartbeat.load_heartbeat_state(rep_w_path)["targets"].values() if v["scope"]["repos"] == ["owner/repo"])
            narrow_direct_only = run(rep_w_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_host", STATUS_PASS, "ok", detail={"source": "service_status"}), repos=("owner/repo",)), 2, worker_host="local")
            rep_broad_rec = run(rep_w_path, doc(DoctorCheck("fleet.cloud_gate.readyz", STATUS_PASS, "ok"), DoctorCheck("fleet.worker_online", STATUS_PASS, "1 worker", detail={"source": "readyz"}), DoctorCheck("fleet.worker_host", STATUS_PASS, "ok", detail={"source": "service_status"}), repos=("owner/repo", "owner/other")), 3, worker_host="local")
            self.assertEqual((rep_narrow_kept["failing_checks"], narrow_direct_only["transition"], rep_broad_rec["transition"]), (["fleet.worker_host", "fleet.worker_online"], "incomplete", "recovered"))

            # 4c. Partial heartbeats honor fail->warn transitions and clear resolved/zero-workflow-skipped repo failures, while still retaining unverified failures when repo inspection aborts or runs offline (#1616).
            f2w_path = root / "partial_fail_to_warn.json"
            run(f2w_path, doc(DoctorCheck("fleet.repo.owner/repo.orphan_branches", STATUS_FAIL, "err"), DoctorCheck("fleet.agent_rules", STATUS_FAIL, "drift"), repos=("owner/repo",)), 0)
            f2w_1 = run(f2w_path, doc(DoctorCheck("fleet.repo.owner/repo.orphan_branches", STATUS_WARN, "1 merged"), DoctorCheck("fleet.agent_rules", STATUS_WARN, "skipped"), repos=("owner/repo", "owner/other")), 1, skip_smoke=True)
            f2w_2 = run(f2w_path, doc(DoctorCheck("fleet.repo.owner/repo.orphan_branches", STATUS_WARN, "1 merged"), DoctorCheck("fleet.agent_rules", STATUS_WARN, "skipped"), repos=("owner/repo", "owner/other")), 2, skip_smoke=True)
            f2w_narrow = next(v for v in fleet_heartbeat.load_heartbeat_state(f2w_path)["targets"].values() if v["scope"]["repos"] == ["owner/repo"])
            self.assertEqual((f2w_1["status"], f2w_1["transition"], f2w_1["should_notify"], f2w_1["failing_checks"], f2w_1["warning_checks"], f2w_narrow["status"], f2w_narrow["failing_checks"], f2w_narrow["warning_checks"], f2w_2["transition"], f2w_2["should_notify"]), ("warn", "changed", True, [], ["fleet.agent_rules", "fleet.repo.owner/repo.orphan_branches"], "warn", [], ["fleet.agent_rules", "fleet.repo.owner/repo.orphan_branches"], "steady_unhealthy", False))
            res_repo_path = root / "partial_resolved_repo.json"
            run(res_repo_path, doc(DoctorCheck("fleet.repo.owner/repo.access", STATUS_FAIL, "500"), DoctorCheck("fleet.repo.owner/repo.web_metadata", STATUS_FAIL, "stale"), DoctorCheck("fleet.credentials.owner/repo", STATUS_FAIL, "missing"), DoctorCheck("fleet.vars.fetch", STATUS_FAIL, "500"), repos=("owner/repo",)), 0)
            res_repo = run(res_repo_path, doc(DoctorCheck("fleet.repo.owner/repo.version_pin", STATUS_PASS, "ok"), DoctorCheck("fleet.credentials.owner/repo", STATUS_SKIP, "zero-workflow", detail={"repo": "owner/repo", "mode": "cloud_zero_workflow"}), DoctorCheck("fleet.repo.owner/other.version_pin", STATUS_FAIL, "drift"), repos=("owner/repo", "owner/other")), 1, skip_smoke=True)
            self.assertEqual((res_repo["failing_checks"], len(fleet_heartbeat.load_heartbeat_state(res_repo_path)["targets"])), (["fleet.repo.owner/other.version_pin"], 1))
            abort_repo_path = root / "partial_aborted_repo.json"
            run(abort_repo_path, doc(DoctorCheck("fleet.repo.owner/repo.version_pin", STATUS_FAIL, "drift"), repos=("owner/repo",)), 0)
            aborted = run(abort_repo_path, doc(DoctorCheck("fleet.repo.owner/repo.access", STATUS_FAIL, "500"), repos=("owner/repo", "owner/other")), 1, skip_smoke=True)
            self.assertEqual(aborted["failing_checks"], ["fleet.repo.owner/repo.access", "fleet.repo.owner/repo.version_pin"])
            off_repo_path = root / "partial_offline_repo.json"
            run(off_repo_path, doc(DoctorCheck("fleet.repo.owner/repo.access", STATUS_FAIL, "500"), DoctorCheck("fleet.credentials.owner/repo", STATUS_FAIL, "missing"), repos=("owner/repo",)), 0)
            off_kept = run(off_repo_path, doc(DoctorCheck("fleet.repos", STATUS_SKIP, "offline"), DoctorCheck("fleet.runners", STATUS_FAIL, "down"), repos=("owner/repo", "owner/other")), 1, offline=True)
            self.assertEqual(off_kept["failing_checks"], ["fleet.credentials.owner/repo", "fleet.repo.owner/repo.access", "fleet.runners"])
            # Incomplete workflow scan (version_pin FAIL) must not let credentials SKIP erase prior credentials failure; partial vars fetch must not downgrade/clear prior vars failures; another repo's vars fetch failure clears a resolved narrow vars.fetch slot.
            wf_scan_path = root / "incomplete_wf_scan_cred.json"
            run(wf_scan_path, doc(DoctorCheck("fleet.credentials.owner/repo", STATUS_FAIL, "missing"), repos=("owner/repo",)), 0)
            wf_scan = run(wf_scan_path, doc(DoctorCheck("fleet.repo.owner/repo.version_pin", STATUS_FAIL, "fetch err"), DoctorCheck("fleet.credentials.owner/repo", STATUS_SKIP, "no workflows", detail={"repo": "owner/repo", "mode": "not_applicable"}), repos=("owner/repo", "owner/other")), 1, skip_smoke=True)
            self.assertEqual(wf_scan["failing_checks"], ["fleet.credentials.owner/repo", "fleet.repo.owner/repo.version_pin"])
            pvars_path = root / "partial_vars_downgrade.json"
            run(pvars_path, doc(DoctorCheck("fleet.vars.CODE_MOWER_OWNER_LOGIN", STATUS_FAIL, "drift"), DoctorCheck("fleet.vars.retired", STATUS_FAIL, "set"), repos=("owner/repo",)), 0)
            pvars = run(pvars_path, doc(DoctorCheck("fleet.vars.fetch", STATUS_FAIL, "500", detail={"errors": {"owner/repo": "HTTP 500"}}), DoctorCheck("fleet.vars.CODE_MOWER_OWNER_LOGIN", STATUS_WARN, "unset"), DoctorCheck("fleet.vars.retired", STATUS_PASS, "clean"), repos=("owner/repo", "owner/other")), 1, skip_smoke=True)
            self.assertEqual((pvars["failing_checks"], pvars["warning_checks"]), (["fleet.vars.CODE_MOWER_OWNER_LOGIN", "fleet.vars.fetch", "fleet.vars.retired"], []))
            other_vf_path = root / "other_repo_vars_fetch.json"
            run(other_vf_path, doc(DoctorCheck("fleet.vars.fetch", STATUS_FAIL, "500", detail={"errors": {"owner/repo": "HTTP 500"}}), repos=("owner/repo",)), 0)
            other_vf = run(other_vf_path, doc(DoctorCheck("fleet.vars.fetch", STATUS_FAIL, "500", detail={"errors": {"owner/other": "HTTP 500"}}), repos=("owner/repo", "owner/other")), 1, skip_smoke=True)
            self.assertEqual((other_vf["failing_checks"], len(fleet_heartbeat.load_heartbeat_state(other_vf_path)["targets"])), (["fleet.vars.fetch"], 1))
            # Repository casing changes (including legacy mixed-case state files) must not erase unresolved repo or unverified credential failures (#1616).
            case_cred_path = root / "case_cred_skip.json"
            leg_case_scope = {"repos": ["Owner/Repo"], "runners_host": "local", "worker_host": "local", "cloud_gate_url": gate, "gh_host": "github.com", "offline": False, "skip_smoke": False, "skip_worker": False, "smoke_providers": ["claude"], "worker_probe_modes": [], "worker_failed_modes": [], "worker_failed_checks": {}}
            leg_case_entry = {"status": "fail", "fingerprint": "sha256:legcase", "failing_checks": ["fleet.credentials.Owner/Repo", "fleet.repo.Owner/Repo.version_pin"], "warning_checks": [], "checked_at": T0.strftime("%Y-%m-%dT%H:%M:%SZ"), "scope": leg_case_scope}
            fleet_heartbeat.save_heartbeat_state(case_cred_path, {"schema_version": fleet_heartbeat.SCHEMA_VERSION, **leg_case_entry, "targets": {"local:github.com::legcase": leg_case_entry}})
            case_kept = run(case_cred_path, doc(DoctorCheck("fleet.repo.owner/repo.version_pin", STATUS_FAIL, "fetch err"), DoctorCheck("fleet.credentials.owner/repo", STATUS_SKIP, "no workflows", detail={"repo": "owner/repo", "mode": "not_applicable"}), repos=("owner/repo", "owner/other")), 1, skip_smoke=True)
            case_narrow = next(v for v in fleet_heartbeat.load_heartbeat_state(case_cred_path)["targets"].values() if [r.lower() for r in v["scope"]["repos"]] == ["owner/repo"])
            case_clear = run(case_cred_path, doc(DoctorCheck("fleet.repo.owner/repo.version_pin", STATUS_PASS, "ok"), DoctorCheck("fleet.credentials.owner/repo", STATUS_SKIP, "zero-workflow", detail={"repo": "owner/repo", "mode": "cloud_zero_workflow"}), DoctorCheck("fleet.repo.owner/other.version_pin", STATUS_FAIL, "drift"), repos=("owner/repo", "owner/other")), 2, skip_smoke=True)
            self.assertEqual((case_kept["failing_checks"], case_narrow["failing_checks"], case_clear["failing_checks"], len(fleet_heartbeat.load_heartbeat_state(case_cred_path)["targets"])), (["fleet.credentials.owner/repo", "fleet.repo.owner/repo.version_pin"], ["fleet.credentials.owner/repo", "fleet.repo.owner/repo.version_pin"], ["fleet.repo.owner/other.version_pin"], 1))
            # Workflow removal (version_pin WARN + credentials SKIP not_applicable) clears resolved credential failures, and casing-only changes on a single legacy slot stay steady_unhealthy (#1616).
            wf_rm_path = root / "wf_removed_cred.json"
            run(wf_rm_path, doc(DoctorCheck("fleet.credentials.owner/repo", STATUS_FAIL, "missing"), repos=("owner/repo",)), 0)
            wf_rm = run(wf_rm_path, doc(DoctorCheck("fleet.repo.owner/repo.version_pin", STATUS_WARN, "no workflows"), DoctorCheck("fleet.credentials.owner/repo", STATUS_SKIP, "no workflows", detail={"repo": "owner/repo", "mode": "not_applicable"}), repos=("owner/repo", "owner/other")), 1, skip_smoke=True)
            self.assertEqual((wf_rm["status"], wf_rm["failing_checks"], wf_rm["warning_checks"]), ("warn", [], ["fleet.repo.owner/repo.version_pin"]))
            steady_case_path = root / "steady_case_single.json"
            leg_single = {"status": "fail", "fingerprint": fleet_heartbeat._fingerprint_for(["fleet.repo.Owner/Repo.version_pin"], []), "failing_checks": ["fleet.repo.Owner/Repo.version_pin"], "warning_checks": [], "checked_at": T0.strftime("%Y-%m-%dT%H:%M:%SZ"), "scope": leg_case_scope}
            fleet_heartbeat.save_heartbeat_state(steady_case_path, {"schema_version": fleet_heartbeat.SCHEMA_VERSION, **leg_single, "targets": {"local:github.com::legsingle": leg_single}})
            steady_case = run(steady_case_path, doc(DoctorCheck("fleet.repo.owner/repo.version_pin", STATUS_FAIL, "drift"), repos=("owner/repo",)), 1)
            self.assertEqual((steady_case["transition"], steady_case["should_notify"], steady_case["failing_checks"]), ("steady_unhealthy", False, ["fleet.repo.owner/repo.version_pin"]))
            # Skipping credentials for owner/app must not suppress recovery of dotted sibling owner/app.docs, and credential skips without detail.mode fail closed (#1616).
            sib_path = root / "dotted_sibling_cred.json"
            run(sib_path, doc(DoctorCheck("fleet.credentials.owner/app.docs", STATUS_FAIL, "missing"), repos=("owner/app", "owner/app.docs")), 0)
            sib_rec = run(sib_path, doc(DoctorCheck("fleet.repo.owner/app.version_pin", STATUS_PASS, "ok"), DoctorCheck("fleet.credentials.owner/app", STATUS_SKIP, "zero-workflow", detail={"repo": "owner/app", "mode": "cloud_zero_workflow"}), DoctorCheck("fleet.credentials.owner/app.docs", STATUS_PASS, "ready"), repos=("owner/app", "owner/app.docs")), 1)
            self.assertEqual((sib_rec["transition"], sib_rec["should_notify"]), ("recovered", True))
            nodet_path = root / "cred_skip_no_detail.json"
            run(nodet_path, doc(DoctorCheck("fleet.credentials.owner/repo", STATUS_FAIL, "missing"), repos=("owner/repo",)), 0)
            nodet_inc = run(nodet_path, doc(DoctorCheck("fleet.repo.owner/repo.version_pin", STATUS_PASS, "ok"), DoctorCheck("fleet.credentials.owner/repo", STATUS_SKIP, "skipped"), repos=("owner/repo",)), 1)
            self.assertEqual((nodet_inc["transition"], nodet_inc["should_notify"]), ("incomplete", False))


if __name__ == "__main__":
    unittest.main()
