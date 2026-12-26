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

from code_mower import cli, doctor_fleet, fleet_heartbeat, runners
from code_mower.doctor_checks.models import STATUS_FAIL, STATUS_PASS, STATUS_SKIP, STATUS_WARN, DoctorCheck

T0 = datetime(2026, 4, 16, 9, 0, 0, tzinfo=timezone.utc)
def _doc(*checks: DoctorCheck, repos: tuple[str, ...] = ("owner/repo",)) -> doctor_fleet.FleetReport:
    return doctor_fleet.FleetReport("2.1.0", "a" * 40, repos, checks, 10)
def _smoke(*items: tuple[str, bool, str], venv_issues: list[str] | None = None) -> dict:
    checks = [{"provider": p, "ok": ok, "status": st, "detail": "raw detail"} for p, ok, st in items]
    all_ok = bool(checks) and all(c["ok"] for c in checks)
    return {"ok": all_ok, "status": "ok" if all_ok else "failed", "checks": checks, **({"venv_issues": venv_issues} if venv_issues else {})}


class FleetHeartbeatTests(unittest.TestCase):
    def setUp(self) -> None:
        self._isolated_home = tempfile.TemporaryDirectory()
        self.addCleanup(self._isolated_home.cleanup)
        home_patch = patch.object(Path, "home", return_value=Path(self._isolated_home.name))
        home_patch.start()
        self.addCleanup(home_patch.stop)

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
            run_err = fleet_heartbeat.run_fleet_heartbeat(state_file=state, fleet_doctor_fn=ok_doc, runners_smoke_fn=lambda **_k: (_ for _ in ()).throw(runners.RunnerError("ssh timeout")), now_fn=lambda: T0 + timedelta(hours=3), env=base_env)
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
            res_err = fleet_heartbeat.run_fleet_heartbeat(state_file=Path(tmp) / "err.json", fleet_doctor_fn=ok_doc, runners_smoke_fn=lambda **_k: (_ for _ in ()).throw(runners.RunnerError("ssh timeout")), now_fn=lambda: T0, env={})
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

    def test_worker_host_flag_env_config_and_launchd_plist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, cfg = root / "hb-wh.json", root / "fleet.json"
            cfg.write_text(json.dumps({"repos": ["owner/repo"], "worker_host": "cfg-worker.local"}), encoding="utf-8")
            seen_doc: list[tuple[object, object, object]] = []
            seen_smoke: list[object] = []
            ok_doc = lambda **kw: (seen_doc.append((kw.get("worker_host"), kw.get("runners_host"), kw.get("skip_smoke"))), _doc(DoctorCheck("fleet.worker_online", STATUS_PASS, "ok")))[1]  # noqa: E731
            ok_smoke = lambda **kw: (seen_smoke.append(kw.get("host")), _smoke(("claude", True, "ok")))[1]  # noqa: E731

            # fleet.json worker_host -> isolated worker slot (skips duplicate doctor smoke); migrating off a failed legacy runners_host starts cleanly without sticking in incomplete.
            fleet_heartbeat.run_fleet_heartbeat(state_file=state, runners_host="cfg-worker.local", fleet_doctor_fn=lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_FAIL, "stale")), runners_smoke_fn=ok_smoke, now_fn=lambda: T0 - timedelta(hours=1), env={}, home=root)
            r1 = fleet_heartbeat.run_fleet_heartbeat(state_file=state, fleet_config=cfg, fleet_doctor_fn=ok_doc, runners_smoke_fn=ok_smoke, now_fn=lambda: T0, env={}, home=root)
            r2 = fleet_heartbeat.run_fleet_heartbeat(state_file=state, fleet_config=cfg, fleet_doctor_fn=ok_doc, runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=1), env={}, home=root)
            self.assertEqual((r1["transition"], r2["transition"], seen_doc[-1], seen_smoke[-1]), ("initial_ok", "steady_ok", (None, None, True), "cfg-worker.local"))

            # --skip-smoke forwards skip_smoke=True to doctor_fleet; worker-only host uses worker_service.run_worker_smoke with sanitized SSH run env and supports antigravity lane.
            fleet_heartbeat.run_fleet_heartbeat(state_file=state, fleet_config=cfg, skip_smoke=True, fleet_doctor_fn=ok_doc, now_fn=lambda: T0 + timedelta(hours=1), env={}, home=root)
            self.assertEqual(seen_doc[-1][2], True)
            ws_calls: list[dict[str, object]] = []
            ssh_envs: list[object] = []
            with patch.object(fleet_heartbeat.worker_service, "run_worker_smoke", side_effect=lambda **kw: (ws_calls.append(kw), _smoke(("antigravity", True, "ok")))[1]), patch.object(runners, "run_runners_smoke", side_effect=AssertionError("must not call legacy runners smoke on worker-only host")):
                fleet_heartbeat.run_fleet_heartbeat(state_file=state, fleet_config=cfg, providers="antigravity", fleet_doctor_fn=ok_doc, now_fn=lambda: T0 + timedelta(hours=1), env={"CODE_MOWER_WORKER_TOKEN": "secret-tok"}, home=root)
            with patch.object(subprocess, "run", side_effect=lambda *_a, **kw: (ssh_envs.append(kw.get("env")), subprocess.CompletedProcess(["ssh"], 0, "", ""))[1]):
                ws_calls[0]["run"](["ssh", "cfg-worker.local"])  # type: ignore[operator]
            self.assertEqual((len(ws_calls), ws_calls[0]["host"], ws_calls[0]["lanes"], "CODE_MOWER_WORKER_TOKEN" in ws_calls[0]["env"], "CODE_MOWER_WORKER_TOKEN" in ssh_envs[0]), (1, "cfg-worker.local", ["antigravity"], False, False))

            # Probed 0-runner fleet.runners SKIP recovers prior fleet.runners & smoke.venv (even with --skip-smoke), suppresses legacy venv warnings, and reuses doctor fleet.worker_smoke on dual-host without running worker smoke twice.
            zero_state = root / "hb-zero.json"
            zero_doc = lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_SKIP, "skipped (0 legacy Actions runners registered on cfg-worker.local)", detail={"host": "cfg-worker.local", "runner_count": 0}))  # noqa: E731
            fleet_heartbeat.run_fleet_heartbeat(state_file=zero_state, runners_host="cfg-worker.local", fleet_doctor_fn=lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_FAIL, "stale")), runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok"), venv_issues=["missing"]), now_fn=lambda: T0, env={}, home=root)
            r_zero_skip = fleet_heartbeat.run_fleet_heartbeat(state_file=zero_state, runners_host="cfg-worker.local", skip_smoke=True, fleet_doctor_fn=zero_doc, now_fn=lambda: T0 + timedelta(hours=1), env={}, home=root)
            self.assertEqual((r_zero_skip["status"], r_zero_skip["transition"], r_zero_skip["warning_checks"]), ("ok", "recovered", []))
            r_zero_rec = fleet_heartbeat.run_fleet_heartbeat(state_file=zero_state, runners_host="cfg-worker.local", fleet_doctor_fn=zero_doc, runners_smoke_fn=lambda **_k: _smoke(("claude", True, "ok"), venv_issues=["shared runner venv missing"]), now_fn=lambda: T0 + timedelta(hours=2), env={}, home=root)
            self.assertEqual((r_zero_rec["status"], r_zero_rec["warning_checks"]), ("ok", []))
            zero_with_ws = lambda **_k: _doc(DoctorCheck("fleet.runners", STATUS_SKIP, "skipped (0 legacy Actions runners registered on legacy.local)", detail={"host": "legacy.local", "runner_count": 0}), DoctorCheck("fleet.worker_smoke", STATUS_PASS, "worker smoke passed (claude:ok, codex:ok)", detail={"lanes": {"claude": "ok", "codex": "ok"}}))  # noqa: E731
            with patch.object(fleet_heartbeat.worker_service, "run_worker_smoke", side_effect=AssertionError("must reuse doctor fleet.worker_smoke on dual-host")), patch.object(runners, "run_runners_smoke", side_effect=AssertionError("must not call legacy runners smoke when 0 legacy runners and worker_host set")):
                r_dual_reuse = fleet_heartbeat.run_fleet_heartbeat(state_file=zero_state, fleet_config=cfg, runners_host="legacy.local", fleet_doctor_fn=zero_with_ws, now_fn=lambda: T0 + timedelta(hours=3), env={}, home=root)
            self.assertEqual((r_dual_reuse["status"], r_dual_reuse["counts"]["smoke_passed"]), ("ok", 2))
            dual_ws: list[object] = []
            with patch.object(fleet_heartbeat.worker_service, "run_worker_smoke", side_effect=lambda **kw: (dual_ws.append(kw["host"]), _smoke(("claude", True, "ok")))[1]), patch.object(runners, "run_runners_smoke", side_effect=AssertionError("must not call legacy runners smoke when 0 legacy runners and worker_host set")):
                fleet_heartbeat.run_fleet_heartbeat(state_file=zero_state, fleet_config=cfg, runners_host="legacy.local", fleet_doctor_fn=zero_doc, now_fn=lambda: T0 + timedelta(hours=4), env={}, home=root)
            self.assertEqual(dual_ws, ["cfg-worker.local"])

            # Partial worker smoke (--providers subset) cannot falsely clear a prior smoke failure; full worker smoke recovers it.
            ws_state = root / "hb-ws.json"
            both_smoke = lambda **_k: _smoke(("claude", True, "ok"), ("codex", True, "ok"))  # noqa: E731
            bad_codex = lambda **_k: _smoke(("claude", True, "ok"), ("codex", False, "auth_error"))  # noqa: E731
            fleet_heartbeat.run_fleet_heartbeat(state_file=ws_state, fleet_config=cfg, fleet_doctor_fn=ok_doc, runners_smoke_fn=bad_codex, now_fn=lambda: T0, env={}, home=root)
            r_ws_filt = fleet_heartbeat.run_fleet_heartbeat(state_file=ws_state, fleet_config=cfg, providers="claude", fleet_doctor_fn=ok_doc, runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=1), env={}, home=root)
            r_ws_full = fleet_heartbeat.run_fleet_heartbeat(state_file=ws_state, fleet_config=cfg, fleet_doctor_fn=ok_doc, runners_smoke_fn=both_smoke, now_fn=lambda: T0 + timedelta(hours=2), env={}, home=root)
            self.assertEqual((r_ws_filt["transition"], r_ws_full["transition"]), ("incomplete", "recovered"))

            # CODE_MOWER_FLEET_WORKER_HOST overrides fleet.json worker_host; explicit --worker-host overrides env; distinct legacy runners_host gets distinct state slot.
            fleet_heartbeat.run_fleet_heartbeat(state_file=state, fleet_config=cfg, fleet_doctor_fn=ok_doc, runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=2), env={"CODE_MOWER_FLEET_WORKER_HOST": "env-worker.local"}, home=root)
            self.assertEqual(seen_smoke[-1], "env-worker.local")
            fleet_heartbeat.run_fleet_heartbeat(state_file=state, fleet_config=cfg, worker_host="cli-worker.local", fleet_doctor_fn=ok_doc, runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=3), env={"CODE_MOWER_FLEET_WORKER_HOST": "env-worker.local"}, home=root)
            self.assertEqual((seen_doc[-1][:2], seen_smoke[-1]), (("cli-worker.local", None), "cli-worker.local"))
            split_state = root / "hb-split.json"
            fail_doc = lambda **kw: _doc(DoctorCheck("fleet.runners", STATUS_FAIL, "down"))  # noqa: E731
            fleet_heartbeat.run_fleet_heartbeat(state_file=split_state, fleet_config=cfg, fleet_doctor_fn=fail_doc, runners_smoke_fn=ok_smoke, now_fn=lambda: T0, env={"CODE_MOWER_FLEET_RUNNERS_HOST": "runner-a.local"}, home=root)
            r_other_leg = fleet_heartbeat.run_fleet_heartbeat(state_file=split_state, fleet_config=cfg, fleet_doctor_fn=ok_doc, runners_smoke_fn=ok_smoke, now_fn=lambda: T0 + timedelta(hours=1), env={"CODE_MOWER_FLEET_RUNNERS_HOST": "runner-b.local"}, home=root)
            self.assertEqual((r_other_leg["transition"], seen_smoke[-1]), ("initial_ok", "runner-b.local"))

            # Conflicting explicit worker_host and runners_host fail closed in both run_fleet_heartbeat and render_launchd_plist.
            with self.assertRaisesRegex(ValueError, "conflicting"):
                fleet_heartbeat.run_fleet_heartbeat(state_file=state, worker_host="a.local", runners_host="b.local", fleet_doctor_fn=ok_doc, runners_smoke_fn=ok_smoke, now_fn=lambda: T0, env={}, home=root)
            with self.assertRaisesRegex(ValueError, "conflicting"):
                fleet_heartbeat.render_launchd_plist(program=["/opt/bin/code-mower"], worker_host="a.local", runners_host="b.local", log_dir=root, env={"PATH": "/usr/bin:/bin"})
            with self.assertRaises(runners.RunnerError):
                fleet_heartbeat.render_launchd_plist(program=["/opt/bin/code-mower"], log_dir=root, env={"PATH": "/usr/bin:/bin", "CODE_MOWER_FLEET_WORKER_HOST": "bad host"})

            # launchd plist preserves explicit host flags faithfully, keeps validated CODE_MOWER_FLEET_WORKER_HOST env, and honors configured fleet.json/env worker_host for --providers validation.
            plist_data = plistlib.loads(fleet_heartbeat.render_launchd_plist(program=["/opt/bin/code-mower"], worker_host="mac-mini.local", log_dir=root, env={"PATH": "/usr/bin:/bin", "CODE_MOWER_FLEET_WORKER_HOST": "mac-mini.local"}).encode("utf-8"))
            self.assertTrue("--worker-host" in plist_data["ProgramArguments"] and "mac-mini.local" in plist_data["ProgramArguments"] and "--runners-host" not in plist_data["ProgramArguments"] and plist_data["EnvironmentVariables"]["CODE_MOWER_FLEET_WORKER_HOST"] == "mac-mini.local")
            plist_both = plistlib.loads(fleet_heartbeat.render_launchd_plist(program=["/opt/bin/code-mower"], worker_host="mac-mini.local", runners_host="mac-mini.local", log_dir=root, env={"PATH": "/usr/bin:/bin"}).encode("utf-8"))
            self.assertTrue("--worker-host" in plist_both["ProgramArguments"] and "--runners-host" in plist_both["ProgramArguments"])
            plist_cfg_prov = plistlib.loads(fleet_heartbeat.render_launchd_plist(program=["/opt/bin/code-mower"], fleet_config=cfg, providers="antigravity", log_dir=root, env={"PATH": "/usr/bin:/bin"}).encode("utf-8"))
            self.assertIn("antigravity", plist_cfg_prov["ProgramArguments"])
            plist_env_prov = plistlib.loads(fleet_heartbeat.render_launchd_plist(program=["/opt/bin/code-mower"], providers="antigravity", log_dir=root, env={"PATH": "/usr/bin:/bin", "CODE_MOWER_FLEET_WORKER_HOST": "mac-mini.local"}).encode("utf-8"))
            self.assertIn("antigravity", plist_env_prov["ProgramArguments"])
            with self.assertRaises(runners.RunnerError):
                fleet_heartbeat.render_launchd_plist(program=["/opt/bin/code-mower"], worker_host="mac-mini.local", providers="antigravity", log_dir=root, env={"PATH": "/usr/bin:/bin", "CODE_MOWER_FLEET_RUNNERS_HOST": "legacy.local"})
            with redirect_stdout(buf := io.StringIO()):
                self.assertEqual(cli.main(["fleet", "heartbeat", "--print-launchd-plist", "--worker-host", "mac-mini.local", "--offline"]), 0)
            self.assertTrue("<string>--worker-host</string>" in buf.getvalue() and "<string>mac-mini.local</string>" in buf.getvalue())


if __name__ == "__main__":
    unittest.main()
