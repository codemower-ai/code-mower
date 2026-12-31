"""Offline unit tests for `code-mower worker` lifecycle CLI, LaunchAgent, smoke, and self-update."""
from __future__ import annotations
import io, json, os, plistlib, shlex, stat, subprocess, sys, tempfile, unittest  # noqa: E401
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock
if str(p := Path(__file__).resolve().parents[1] / "src") not in sys.path: sys.path.insert(0, str(p))  # noqa: E701
from code_mower import __version__, cli, self_update, worker, worker_service  # noqa: E402

class WorkerServiceTests(unittest.TestCase):
    def test_init_dry_run_apply_idempotent_token_and_no_secret_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, cfg_dir = Path(tmp), Path(tmp) / ".config/code-mower"
            cfg_dir.mkdir(parents=True, mode=0o700); (cfg_dir / "fleet.json").write_text(json.dumps({"cloud_gate_url": "https://gate.example.com"}), encoding="utf-8")  # noqa: E702
            (import_env := home / "import.env").write_text("OPENAI_API_KEY=dummy-key\nCODE_MOWER_ANTIGRAVITY_MODEL=gemini-3.1-pro\nCODE_MOWER_ALLOW_AMBIENT_ANTIGRAVITY_HOME=1\nUNSAFE_EXTRA=ignored\n", encoding="utf-8"); os.chmod(import_env, 0o600)  # noqa: E702
            dry = worker_service.run_worker_init(import_env=import_env, apply=False, skip_smoke=True, no_launchctl=True, env={}, home=home)
            self.assertTrue(dry["dry_run"] and dry["ok"] and dry["lanes"] == ["codex", "claude"] and dry["control_plane_url"] == "https://gate.example.com" and not (cfg_dir / "worker.env").exists() and not (home / worker_service.DEFAULT_PLIST_REL).exists())
            applied = worker_service.run_worker_init(import_env=import_env, lanes="codex,claude", concurrency=3, apply=True, skip_smoke=True, no_launchctl=True, env={}, home=home)
            env_path, plist_path = cfg_dir / "worker.env", home / worker_service.DEFAULT_PLIST_REL
            parsed = worker.load_worker_env(env_path, env={})
            first_token, pl = parsed[worker.WORKER_TOKEN_ENV_KEY], plistlib.loads(plist_path.read_bytes())
            self.assertEqual((applied["dry_run"], applied["token_action"], stat.S_IMODE(os.lstat(env_path).st_mode), stat.S_IMODE(os.lstat(plist_path).st_mode), parsed["OPENAI_API_KEY"], parsed["CODE_MOWER_ANTIGRAVITY_MODEL"], parsed["CODE_MOWER_ALLOW_AMBIENT_ANTIGRAVITY_HOME"], "UNSAFE_EXTRA" in parsed), (False, "generated", 0o600, 0o644, "dummy-key", "gemini-3.1-pro", "1", False))
            self.assertTrue(all(first_token not in t and "dummy-key" not in t for t in (json.dumps(applied), worker_service.render_worker_text(applied))))
            self.assertEqual((pl["Label"], pl["LimitLoadToSessionType"], "SessionCreate" in pl, pl["ProgramArguments"][1:4]), (worker_service.LAUNCHAGENT_LABEL, ["Aqua", "Background"], False, ["-P", "-m", "code_mower.worker"]))
            rerun = worker_service.run_worker_init(apply=True, skip_smoke=True, no_launchctl=True, env={}, home=home)
            self.assertEqual((rerun["token_action"], worker.load_worker_env(env_path, env={})[worker.WORKER_TOKEN_ENV_KEY]), ("preserved", first_token))

    def test_service_install_status_remove_guards_and_non_posix_plist_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, env_path = Path(tmp), Path(tmp) / ".config/code-mower/worker.env"
            env_path.parent.mkdir(parents=True, mode=0o700)
            env_path.write_text("CODE_MOWER_WORKER_TOKEN=cmw-unit-tok-0001\n", encoding="utf-8"); os.chmod(env_path, 0o644)  # noqa: E702
            self.assertRaisesRegex(worker_service.WorkerServiceError, "unsafe owner/mode", worker_service.run_worker_service_install, env_file=env_path, no_launchctl=True, env={}, home=home)
            (link_env := home / "link.env").symlink_to(env_path)
            self.assertRaisesRegex(worker_service.WorkerServiceError, "symlink", worker_service.run_worker_service_install, env_file=link_env, no_launchctl=True, env={}, home=home)
            os.chmod(env_path, 0o600)
            self.assertRaisesRegex(worker_service.WorkerServiceError, "control-plane URL is required", worker_service.run_worker_service_install, env_file=env_path, no_launchctl=True, env={}, home=home)
            self.assertRaisesRegex(worker_service.WorkerServiceError, "distinct", worker_service.run_worker_service_install, env_file=env_path, plist_path=env_path, control_plane_url="https://cp.example.com", no_launchctl=True, env={}, home=home)
            self.assertTrue(worker_service.run_worker_service_install(env_file=env_path, control_plane_url="http://127.0.0.1:8080", lanes="codex,antigravity", concurrency=2, no_launchctl=True, allow_insecure_localhost=True, env={}, home=home)["ok"])
            pl = plistlib.loads((pl_path := home / worker_service.DEFAULT_PLIST_REL).read_bytes())
            with mock.patch.object(worker_service.os, "name", "nt"): worker_service._write_plist_atomic(pl_path, pl, home=home)  # noqa: E701
            st = worker_service.run_worker_service_status(env_file=env_path, no_launchctl=True, env={}, home=home)
            self.assertEqual((st["healthy"], st["plist_ok"], st["env_ok"], st["token_present"], st["session_create"], st["lanes"], st["concurrency"], st["version"], "--allow-insecure-localhost" in pl["ProgramArguments"]), (True, True, True, True, False, ["codex", "antigravity"], 2, __version__, True))
            self.assertNotIn("cmw-unit-tok-0001", json.dumps(st))
            for bad_pl_obj, want in (({**pl, "ProgramArguments": ["/bin/echo", "-m", "code_mower.worker"]}, "ProgramArguments"), ({**pl, "ProgramArguments": [sys.executable, "-P", "-m", "code_mower.worker", "--exec-lane=codex"]}, "ProgramArguments"), ({**pl, "ProgramArguments": [sys.executable, "-P", "-m", "code_mower.worker", "--control-plane-url", "https://user:secret-pass@cp.example.com/?tok=xyz"]}, "control-plane URL"), ({**pl, "Program": "/bin/sh"}, "Program")):
                (bad_pl := home / "bad.plist").write_bytes(plistlib.dumps(bad_pl_obj))
                bad_st = worker_service.run_worker_service_status(env_file=env_path, plist_path=bad_pl, no_launchctl=True, env={}, home=home)
                self.assertTrue(not bad_st["healthy"] and want in " ".join(bad_st["issues"]) and (bad_st["control_plane_url"] is None if want == "control-plane URL" else True) and "secret-pass" not in json.dumps(bad_st) and "tok=xyz" not in json.dumps(bad_st))
            with mock.patch.object(worker_service.sys, "platform", "darwin"):
                self.assertFalse(worker_service.run_worker_service_status(env_file=env_path, no_launchctl=False, run=lambda a, **_kw: subprocess.CompletedProcess(a, 0, "code-mower 2.1.0\n" if "--version" in a else "state = waiting\n", ""), env={}, home=home)["healthy"])
                rcmds: list[list[str]] = []; self.assertRaisesRegex(worker_service.WorkerServiceError, "LaunchAgent plist invalid|Label", worker_service.run_worker_service_restart, plist_path=bad_pl, no_launchctl=False, run=lambda a, **_kw: (rcmds.append(list(a)), subprocess.CompletedProcess(a, 1 if "kickstart" in a else 0, "", ""))[1], env={}, home=home); self.assertFalse(any("bootstrap" in c for c in rcmds))  # noqa: E702
            (custom_env := home / "custom.env").write_text("CODE_MOWER_WORKER_TOKEN=cmw-tok-9999\n", encoding="utf-8"); os.chmod(custom_env, 0o600)  # noqa: E702
            for fn, kw in ((worker_service.run_worker_service_install, {"env_file": env_path, "plist_path": custom_env, "control_plane_url": "https://cp.example.com"}), (worker_service.run_worker_service_remove, {"plist_path": custom_env, "remove_env": False}), (worker_service.run_worker_service_remove, {"plist_path": pl_path, "env_file": custom_env, "remove_env": True}), (worker_service.run_worker_service_remove, {"plist_path": bad_pl, "remove_env": True})):
                self.assertRaises(worker_service.WorkerServiceError, fn, no_launchctl=True, env={}, home=home, **kw)
            worker_service.run_worker_service_install(env_file=env_path, plist_path=(custom_pl := home / "custom-agent"), control_plane_url="https://cp.example.com", no_launchctl=True, env={}, home=home)
            self.assertTrue(worker_service.run_worker_service_remove(plist_path=custom_pl, no_launchctl=True, env={}, home=home)["plist_removed"] and not custom_pl.exists())
            pl_path.unlink(); self.assertRaisesRegex(worker_service.WorkerServiceError, "refusing --remove-env", worker_service.run_worker_service_remove, remove_env=True, no_launchctl=True, env={}, home=home); self.assertTrue(env_path.exists() and custom_env.exists())  # noqa: E702

    def test_worker_smoke_strips_secrets_and_exercises_antigravity_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, env_path, seen_envs, seen_argvs = Path(tmp), Path(tmp) / ".config/code-mower/worker.env", [], []
            env_path.parent.mkdir(parents=True, mode=0o700); env_path.write_text("CODE_MOWER_WORKER_TOKEN=cmw-tok-1234\nGITHUB_TOKEN=gh-dummy\nOPENAI_API_KEY=dummy-k\nCLAUDE_CODE_OAUTH_TOKEN=dummy-o\nCODE_MOWER_ALLOW_AMBIENT_ANTIGRAVITY_HOME=1\n", encoding="utf-8"); os.chmod(env_path, 0o600)  # noqa: E702
            def fake_run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
                seen_envs.append(dict(kw.get("env") or {})); seen_argvs.append(list(argv))  # type: ignore[arg-type]  # noqa: E702
                if argv[0] == "claude": return subprocess.CompletedProcess(argv, 0, json.dumps({"result": "ok", "is_error": False}), "")  # noqa: E701
                if argv[0] == "codex": return subprocess.CompletedProcess(argv, 0, "codex 0.25.0\n" if argv[1] == "--version" else "ok\n", "")  # noqa: E701
                if argv[0] == "agy": return subprocess.CompletedProcess(argv, 0, "agy 1.5.30\n" if "--version" in argv else json.dumps({"status": "SUCCESS", "is_error": False, "result": "ok"}), "")  # noqa: E701
                raise AssertionError(f"unexpected argv: {argv}")
            res = worker_service.run_worker_smoke(lanes="codex,claude,antigravity", env_file=env_path, run=fake_run, env={"PATH": "/usr/bin:/bin"}, home=home)
            self.assertEqual((res["ok"], res["summary"]["passed"], [c["provider"] for c in res["checks"]], any(a[0] == "agy" and "--print" in a for a in seen_argvs), "cmw-tok-1234" in json.dumps(res)), (True, 3, ["codex", "claude", "antigravity"], True, False))
            self.assertTrue(seen_envs and all(worker.WORKER_TOKEN_ENV_KEY not in e and "GITHUB_TOKEN" not in e for e in seen_envs))

    def test_self_update_separate_interpreter_remote_ssh_and_cli_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, sep_cmds, sep_envs = Path(tmp), [], []
            worker_service.run_worker_init(control_plane_url="https://cp.example.com", python_exe=home / "worker-venv/bin/python", apply=True, skip_smoke=True, no_launchctl=True, env={}, home=home)
            def sep_run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
                sep_cmds.append(list(argv)); sep_envs.append(dict(kw.get("env") or {}))  # type: ignore[arg-type]  # noqa: E702
                return subprocess.CompletedProcess(argv, 0, f"code-mower {'2.2.0' if any('install' in c for c in sep_cmds) else '2.1.0'}\n" if "code_mower.cli" in argv else "", "")
            sep_res = worker_service.run_worker_self_update(version="2.2.0", apply=True, no_launchctl=True, run=sep_run, env={"PIP_TARGET": "/tmp/x", "VIRTUAL_ENV": "/tmp/v", "UV_PYTHON": "/tmp/u"}, home=home)
            self.assertTrue(sep_res["ok"] and sep_res["after_version"] == "2.2.0" and any(c[:5] == [str(home / "worker-venv/bin/python"), "-P", "-m", "pip", "install"] for c in sep_cmds) and any("PIP_TARGET" not in e and "VIRTUAL_ENV" not in e and "UV_PYTHON" not in e and e.get("PIP_USER") == "0" and e.get("PYTHONNOUSERSITE") == "1" for e in sep_envs))
            (bad_pl := home / "empty.plist").write_bytes(plistlib.dumps({"Label": worker_service.LAUNCHAGENT_LABEL, "ProgramArguments": []}))
            self.assertRaisesRegex(worker_service.WorkerServiceError, "ProgramArguments", worker_service.run_worker_self_update, version="2.2.0", plist_path=bad_pl, no_launchctl=True, env={}, home=home)
            worker_service.run_worker_init(control_plane_url="https://cp.example.com", python_exe=sys.executable, apply=True, skip_smoke=True, no_launchctl=True, env={}, home=home)
            with mock.patch.object(self_update, "run_self_update", side_effect=AssertionError("wrong")), mock.patch.object(worker_service.shutil, "which", return_value="/usr/local/bin/uv"):
                dry_uv = worker_service.run_worker_self_update(version="2.2.0", apply=False, no_launchctl=True, run=lambda a, **_kw: subprocess.CompletedProcess(a, 1 if "pip" in a else 0, "code-mower 2.1.0\n" if "code_mower.cli" in a else "", ""), env={"XDG_DATA_HOME": str(home), "PATH": "/usr/local/bin"}, home=home)
            self.assertEqual(dry_uv["update"]["command"][:5], ["/usr/local/bin/uv", "pip", "install", "--python", os.path.abspath(sys.executable)])
            rem = worker_service.run_worker_service_status(host="worker.example.internal", run=lambda a, **_kw: subprocess.CompletedProcess(a, 0, json.dumps({"action": "service.status", "ok": True, "healthy": True, "version": "2.2.0"}), ""))
            self.assertEqual((rem["host"], rem["healthy"], rem["version"]), ("worker.example.internal", True, "2.2.0"))
            with mock.patch.object(worker, "run_worker_main", return_value=0) as run_mock: self.assertEqual(cli.main(["worker", "run", "--once"]), 0); run_mock.assert_called_once_with(["--once"])  # noqa: E701, E702
            with redirect_stdout(buf := io.StringIO()): rc = cli.main(["worker", "service", "status", "--env-file", str(home / ".config/code-mower/worker.env"), "--plist-path", str(home / worker_service.DEFAULT_PLIST_REL), "--no-launchctl", "--json"])  # noqa: E701
            self.assertEqual((rc, json.loads(buf.getvalue())["plist_exists"]), (0, True))

    def test_launchctl_bootout_polls_until_unloaded_before_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, env_path = Path(tmp), Path(tmp) / ".config/code-mower/worker.env"
            env_path.parent.mkdir(parents=True, mode=0o700)
            env_path.write_text("CODE_MOWER_WORKER_TOKEN=cmw-tok-boot\n", encoding="utf-8")
            os.chmod(env_path, 0o600)
            gui_domain, user_domain = worker_service._launchd_domains()
            target, user_target = f"{gui_domain}/{worker_service.LAUNCHAGENT_LABEL}", f"{user_domain}/{worker_service.LAUNCHAGENT_LABEL}"
            for mode in ("install", "restart"):
                cmds: list[list[str]] = []
                print_rcs = iter([0, 113])
                def fake_run(argv: list[str], *, _cmds: list[list[str]] = cmds, _rcs: object = print_rcs, _ut: str = user_target, **_kw: object) -> subprocess.CompletedProcess[str]:
                    _cmds.append(list(argv))
                    if argv[:2] == ["launchctl", "kickstart"]: return subprocess.CompletedProcess(argv, 1, "", "not loaded")  # noqa: E701
                    if argv[:3] == ["launchctl", "bootout", _ut]: return subprocess.CompletedProcess(argv, 113, "", "not loaded")  # noqa: E701
                    if argv[:2] == ["launchctl", "print"]: return subprocess.CompletedProcess(argv, next(_rcs), "", "")  # type: ignore[arg-type]  # noqa: E701
                    return subprocess.CompletedProcess(argv, 0, "", "")
                with mock.patch.object(worker_service.sys, "platform", "darwin"), mock.patch.object(worker_service.time, "sleep"):
                    if mode == "install":
                        res = worker_service.run_worker_service_install(env_file=env_path, control_plane_url="https://cp.example.com", no_launchctl=False, run=fake_run, env={}, home=home)
                    else:
                        res = worker_service.run_worker_service_restart(no_launchctl=False, run=fake_run, env={}, home=home)
                self.assertEqual((res["ok"], res["launchd_domain"]), (True, gui_domain))
                expected_tail = [["launchctl", "bootout", target], ["launchctl", "print", target], ["launchctl", "print", target], ["launchctl", "bootout", user_target], ["launchctl", "bootstrap", gui_domain, str(home / worker_service.DEFAULT_PLIST_REL)]]
                self.assertEqual(cmds[-5:], expected_tail)
            self.assertFalse(worker_service._wait_until_unloaded(target, run=lambda a, **_kw: subprocess.CompletedProcess(a, 0, "", ""), timeout=0.0, interval=0.0))
            self.assertRaisesRegex(worker_service.WorkerServiceError, "launchctl print failed", worker_service._wait_until_unloaded, target, run=lambda a, **_kw: subprocess.CompletedProcess(a, 1, "", "permission denied"), timeout=0.0, interval=0.0)
            stuck_cmds: list[list[str]] = []
            with mock.patch.object(worker_service.sys, "platform", "darwin"), mock.patch.object(worker_service, "_wait_until_unloaded", return_value=False):
                self.assertRaisesRegex(worker_service.WorkerServiceError, "still loaded", worker_service.run_worker_service_install, env_file=env_path, control_plane_url="https://cp.example.com", no_launchctl=False, run=lambda a, **_kw: (stuck_cmds.append(list(a)), subprocess.CompletedProcess(a, 0, "", ""))[1], env={}, home=home)
            self.assertFalse(any(c[:2] == ["launchctl", "bootstrap"] for c in stuck_cmds))

    def test_install_plist_populates_launchd_path_and_honors_worker_env_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, env_path = Path(tmp), Path(tmp) / ".config/code-mower/worker.env"
            env_path.parent.mkdir(parents=True, mode=0o700)
            env_path.write_text("CODE_MOWER_WORKER_TOKEN=cmw-tok-path\n", encoding="utf-8")
            os.chmod(env_path, 0o600)
            worker_service.run_worker_service_install(env_file=env_path, control_plane_url="https://cp.example.com", no_launchctl=True, env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}, home=home)
            parts = plistlib.loads((home / worker_service.DEFAULT_PLIST_REL).read_bytes())["EnvironmentVariables"]["PATH"].split(os.pathsep)
            local_bin = os.path.abspath(str(home / ".local/bin"))
            self.assertEqual(parts, ["/opt/homebrew/bin", local_bin, "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
            env_path.write_text("CODE_MOWER_WORKER_TOKEN=cmw-tok-path\nPATH=/custom/bin:.:/opt/homebrew/bin\n", encoding="utf-8")
            os.chmod(env_path, 0o600)
            worker_service.run_worker_service_install(env_file=env_path, control_plane_url="https://cp.example.com", no_launchctl=True, env={"PATH": "/usr/bin:/bin"}, home=home)
            custom_parts = plistlib.loads((home / worker_service.DEFAULT_PLIST_REL).read_bytes())["EnvironmentVariables"]["PATH"].split(os.pathsep)
            self.assertEqual(custom_parts[:3], ["/custom/bin", "/opt/homebrew/bin", local_bin])
            self.assertNotIn(".", custom_parts)
            self.assertEqual(len(custom_parts), len(set(custom_parts)))
            child_env = worker.build_auditor_env("codex", home_env={"HOME": str(home)}, artifact_dir=home, worker_env={"PATH": "/custom/bin:."}, ambient_env={"PATH": "/opt/homebrew/bin:/usr/bin"})
            self.assertEqual(child_env["PATH"], "/custom/bin:/opt/homebrew/bin:/usr/bin")

    def test_antigravity_smoke_requires_opt_in_and_uses_ambient_home_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, env_path, seen_envs, seen_argvs, seen_cwds = Path(tmp), Path(tmp) / ".config/code-mower/worker.env", [], [], []
            env_path.parent.mkdir(parents=True, mode=0o700)
            env_path.write_text("CODE_MOWER_WORKER_TOKEN=cmw-tok-agy\nGITHUB_TOKEN=gh-secret\nGH_TOKEN=gh-secret-2\nCODE_MOWER_ANTIGRAVITY_MODEL=gemini-3.1-pro\n", encoding="utf-8")
            os.chmod(env_path, 0o600)
            def fake_run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
                seen_envs.append(dict(kw.get("env") or {}))  # type: ignore[arg-type]
                seen_argvs.append(list(argv))
                seen_cwds.append(str(kw.get("cwd") or ""))
                return subprocess.CompletedProcess(argv, 0, "agy 1.5.30\n" if "--version" in argv else json.dumps({"status": "SUCCESS", "is_error": False, "result": "ok"}), "")
            denied = worker_service.run_worker_smoke(lanes="antigravity", env_file=env_path, run=fake_run, env={"PATH": "/usr/bin:/bin"}, home=home)
            self.assertEqual((denied["ok"], denied["checks"][0]["status"], denied["checks"][0]["isolated_home"], seen_envs), (False, "auth_error", "ephemeral", []))
            self.assertIn("CODE_MOWER_ALLOW_AMBIENT_ANTIGRAVITY_HOME=1", denied["checks"][0]["detail"])
            env_path.write_text("CODE_MOWER_WORKER_TOKEN=cmw-tok-agy\nGITHUB_TOKEN=gh-secret\nGH_TOKEN=gh-secret-2\nCODE_MOWER_ANTIGRAVITY_MODEL=gemini-3.1-pro\nCODE_MOWER_ALLOW_AMBIENT_ANTIGRAVITY_HOME=1\n", encoding="utf-8")
            os.chmod(env_path, 0o600)
            res = worker_service.run_worker_smoke(lanes="antigravity", env_file=env_path, run=fake_run, env={"PATH": "/usr/bin:/bin", "GH_TOKEN": "ambient-gh"}, home=home)
            self.assertTrue(res["ok"] and res["checks"][0]["isolated_home"] == "ambient" and seen_envs)
            self.assertTrue(any("--model" in a and "gemini-3.1-pro" in a for a in seen_argvs))
            for child_env, cwd in zip(seen_envs, seen_cwds, strict=True):
                self.assertEqual(child_env["HOME"], str(home))
                self.assertIn("/opt/homebrew/bin", child_env["PATH"].split(os.pathsep))
                self.assertTrue(child_env["TMPDIR"] and child_env["TMPDIR"] == cwd and not Path(child_env["TMPDIR"]).is_relative_to(home))
                for forbidden in (worker.WORKER_TOKEN_ENV_KEY, "GITHUB_TOKEN", "GH_TOKEN"):
                    self.assertNotIn(forbidden, child_env)

    def test_default_init_apply_smoke_passes_and_remote_smoke_timeout_covers_three_lanes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            def fake_run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                if argv[0] == "claude": return subprocess.CompletedProcess(argv, 0, json.dumps({"result": "ok", "is_error": False}), "")  # noqa: E701
                if argv[0] == "codex": return subprocess.CompletedProcess(argv, 0, "codex 0.25.0\n" if argv[1] == "--version" else "ok\n", "")  # noqa: E701
                raise AssertionError(f"unexpected default-init smoke argv: {argv}")
            applied = worker_service.run_worker_init(control_plane_url="https://cp.example.com", apply=True, skip_smoke=False, no_launchctl=True, run=fake_run, env={"PATH": "/usr/bin:/bin"}, home=home)
            self.assertEqual((applied["ok"], applied["lanes"], applied["smoke"]["ok"], [c["provider"] for c in applied["smoke"]["checks"]]), (True, ["codex", "claude"], True, ["codex", "claude"]))
            seen_timeouts: list[float] = []
            def fake_ssh(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
                seen_timeouts.append(float(kw["timeout"]))  # type: ignore[arg-type]
                return subprocess.CompletedProcess(argv, 0, json.dumps({"action": "smoke", "ok": True, "checks": [{"provider": p, "ok": True, "status": "ok"} for p in ("codex", "claude", "antigravity")]}), "")
            rem = worker_service.run_worker_smoke(host="worker.example.internal", timeout=60.0, run=fake_ssh)
            self.assertTrue(rem["ok"] and seen_timeouts and seen_timeouts[0] >= worker_service.fleet_exec.SSH_TIMEOUT + len(worker.LANE_MODULES) * 60.0 + 30.0)

    def test_headless_launchctl_user_domain_fallback_install_status_restart_remove(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, env_path = Path(tmp), Path(tmp) / ".config/code-mower/worker.env"
            env_path.parent.mkdir(parents=True, mode=0o700)
            env_path.write_text("CODE_MOWER_WORKER_TOKEN=cmw-tok-headless\n", encoding="utf-8")
            os.chmod(env_path, 0o600)
            gui_domain, user_domain = worker_service._launchd_domains()
            gui_target, user_target = f"{gui_domain}/{worker_service.LAUNCHAGENT_LABEL}", f"{user_domain}/{worker_service.LAUNCHAGENT_LABEL}"
            pl_path = home / worker_service.DEFAULT_PLIST_REL
            for rc, err, want in ((5, "", True), (112, "", True), (113, "", True), (125, "", True), (1, "Bootstrap failed: 5: Input/output error", True), (1, "Could not find domain for", True), (1, "Domain does not support specified action", True), (37, "Bootstrap failed: 37: Operation already in progress", False), (13, "Bootstrap failed: 13: Permission denied", False), (1, "permission denied", False)):
                self.assertEqual(worker_service._is_gui_domain_unavailable(subprocess.CompletedProcess(["launchctl"], rc, "", err)), want)
            install_cmds: list[list[str]] = []
            user_prints = iter([0, 113])
            def headless_install_run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                install_cmds.append(list(argv))
                if argv == ["launchctl", "bootout", gui_target]: return subprocess.CompletedProcess(argv, 5, "", "Boot-out failed: 5: Input/output error")  # noqa: E701
                if argv == ["launchctl", "print", gui_domain]: return subprocess.CompletedProcess(argv, 112, "", f"Could not find domain for user {gui_domain}")  # noqa: E701
                if argv == ["launchctl", "bootout", user_target]: return subprocess.CompletedProcess(argv, 0, "", "")  # noqa: E701
                if argv == ["launchctl", "print", user_target]: return subprocess.CompletedProcess(argv, next(user_prints), "", "")  # noqa: E701
                if argv == ["launchctl", "bootstrap", gui_domain, str(pl_path)]: return subprocess.CompletedProcess(argv, 5, "", "Bootstrap failed: 5: Input/output error")  # noqa: E701
                if argv == ["launchctl", "bootstrap", user_domain, str(pl_path)]: return subprocess.CompletedProcess(argv, 0, "", "")  # noqa: E701
                raise AssertionError(f"unexpected argv: {argv}")
            with mock.patch.object(worker_service.sys, "platform", "darwin"), mock.patch.object(worker_service.time, "sleep"):
                inst = worker_service.run_worker_service_install(env_file=env_path, control_plane_url="https://cp.example.com", no_launchctl=False, run=headless_install_run, env={}, home=home)
            pl = plistlib.loads(pl_path.read_bytes())
            self.assertEqual((inst["ok"], inst["launchctl_applied"], inst["launchd_domain"], pl["LimitLoadToSessionType"], "SessionCreate" in pl), (True, True, user_domain, ["Aqua", "Background"], False))
            self.assertEqual(install_cmds, [["launchctl", "bootout", gui_target], ["launchctl", "print", gui_domain], ["launchctl", "bootout", user_target], ["launchctl", "print", user_target], ["launchctl", "print", user_target], ["launchctl", "bootstrap", gui_domain, str(pl_path)], ["launchctl", "print", gui_domain], ["launchctl", "bootstrap", user_domain, str(pl_path)]])
            # Active GUI domain (print gui/<uid> rc=0) fails closed on I/O or generic bootstrap errors without starting a second worker in user/<uid>.
            no_fb_cmds: list[list[str]] = []
            with mock.patch.object(worker_service.sys, "platform", "darwin"):
                for err_rc, err_msg in ((1, "permission denied"), (37, "Bootstrap failed: 37: Operation already in progress"), (5, "Bootstrap failed: 5: Input/output error")):
                    no_fb_cmds.clear()
                    self.assertRaisesRegex(worker_service.WorkerServiceError, "launchctl bootstrap failed", worker_service.run_worker_service_install, env_file=env_path, control_plane_url="https://cp.example.com", no_launchctl=False, run=lambda a, _rc=err_rc, _m=err_msg, **_kw: (no_fb_cmds.append(list(a)), subprocess.CompletedProcess(a, 0 if a == ["launchctl", "print", gui_domain] else (113 if a[1] == "bootout" else _rc), "", "" if a == ["launchctl", "print", gui_domain] else ("not loaded" if a[1] == "bootout" else _m)))[1], env={}, home=home)
                    self.assertFalse(any(a[:3] == ["launchctl", "bootstrap", user_domain] for a in no_fb_cmds))
                # Active GUI domain or inconclusive probe (rc=0 or rc=5) fails closed on bootout exit 5 (never silently removes plist while GUI job may still run).
                for probe_rc, probe_err in ((0, ""), (5, "Input/output error")):
                    self.assertRaisesRegex(worker_service.WorkerServiceError, "launchctl bootout failed", worker_service.run_worker_service_remove, no_launchctl=False, run=lambda a, _prc=probe_rc, _pe=probe_err, **_kw: subprocess.CompletedProcess(a, _prc if a == ["launchctl", "print", gui_domain] else 5, "", _pe if a == ["launchctl", "print", gui_domain] else "Boot-out failed: 5: Input/output error"), env={}, home=home)
                self.assertTrue(pl_path.exists())
                # Double failure across both domains reports both gui/<uid> and user/<uid>.
                self.assertRaisesRegex(worker_service.WorkerServiceError, f"{gui_domain}.*{user_domain}", worker_service.run_worker_service_install, env_file=env_path, control_plane_url="https://cp.example.com", no_launchctl=False, run=lambda a, **_kw: subprocess.CompletedProcess(a, 112 if a == ["launchctl", "print", gui_domain] else (113 if a[1] == "bootout" else 5), "", "Could not find domain" if a == ["launchctl", "print", gui_domain] else ("not loaded" if a[1] == "bootout" else "Bootstrap failed: 5: Input/output error")), env={}, home=home)
                # Status probes both domains, reports launchd_domain, flags duplicate workers, and preserves probe errors even when the other domain is running.
                st_user = worker_service.run_worker_service_status(env_file=env_path, no_launchctl=False, run=lambda a, **_kw: subprocess.CompletedProcess(a, 0, f"code-mower {__version__}\n", "") if "--version" in a else subprocess.CompletedProcess(a, 0 if a == ["launchctl", "print", user_target] else 113, "state = running\npid = 4242\n" if a == ["launchctl", "print", user_target] else "", "Could not find domain"), env={}, home=home)
                self.assertEqual((st_user["healthy"], st_user["loaded"], st_user["running"], st_user["pid"], st_user["launchd_domain"]), (True, True, True, 4242, user_domain))
                st_gui = worker_service.run_worker_service_status(env_file=env_path, no_launchctl=False, run=lambda a, **_kw: subprocess.CompletedProcess(a, 0, f"code-mower {__version__}\n", "") if "--version" in a else subprocess.CompletedProcess(a, 0 if a == ["launchctl", "print", gui_target] else 113, "state = running\npid = 1234\n" if a == ["launchctl", "print", gui_target] else "", "not found"), env={}, home=home)
                self.assertEqual((st_gui["healthy"], st_gui["launchd_domain"]), (True, gui_domain))
                st_dup = worker_service.run_worker_service_status(env_file=env_path, no_launchctl=False, run=lambda a, **_kw: subprocess.CompletedProcess(a, 0, f"code-mower {__version__}\n" if "--version" in a else "state = running\npid = 1234\n", ""), env={}, home=home)
                self.assertTrue(not st_dup["healthy"] and st_dup["loaded"] and any("multiple launchd domains" in i for i in st_dup["issues"]))
                st_partial_err = worker_service.run_worker_service_status(env_file=env_path, no_launchctl=False, run=lambda a, **_kw: subprocess.CompletedProcess(a, 0, f"code-mower {__version__}\n", "") if "--version" in a else subprocess.CompletedProcess(a, 0 if a == ["launchctl", "print", user_target] else 1, "state = running\npid = 4242\n" if a == ["launchctl", "print", user_target] else "", "permission denied"), env={}, home=home)
                self.assertTrue(not st_partial_err["healthy"] and st_partial_err["loaded"] and st_partial_err["launchd_domain"] == user_domain and any("permission denied" in i for i in st_partial_err["issues"]))
                st_none = worker_service.run_worker_service_status(env_file=env_path, no_launchctl=False, run=lambda a, **_kw: subprocess.CompletedProcess(a, 0, f"code-mower {__version__}\n", "") if "--version" in a else subprocess.CompletedProcess(a, 113, "", "not found"), env={}, home=home)
                self.assertEqual((st_none["healthy"], st_none["loaded"], st_none["running"], st_none["launchd_domain"]), (False, False, False, None))
                st_err = worker_service.run_worker_service_status(env_file=env_path, no_launchctl=False, run=lambda a, **_kw: subprocess.CompletedProcess(a, 0, f"code-mower {__version__}\n", "") if "--version" in a else subprocess.CompletedProcess(a, 1, "", "permission denied"), env={}, home=home)
                self.assertTrue(not st_err["healthy"] and any("permission denied" in i for i in st_err["issues"]))
                # Restart kickstarts user/<uid> when gui/<uid> fails, deduplicates any duplicate job in the other domain, and upgrades legacy Aqua-only plists before user/<uid> bootstrap fallback.
                rst_ks = worker_service.run_worker_service_restart(no_launchctl=False, run=lambda a, **_kw: subprocess.CompletedProcess(a, 0 if a == ["launchctl", "kickstart", "-k", user_target] else 113, "", "Could not find domain"), env={}, home=home)
                self.assertEqual((rst_ks["restarted"], rst_ks["method"], rst_ks["launchd_domain"]), (True, "kickstart", user_domain))
                dedup_cmds: list[list[str]] = []
                dedup_prints = iter([0, 113])
                with mock.patch.object(worker_service.time, "sleep"):
                    rst_dedup = worker_service.run_worker_service_restart(no_launchctl=False, run=lambda a, **_kw: (dedup_cmds.append(list(a)), subprocess.CompletedProcess(a, next(dedup_prints) if a == ["launchctl", "print", user_target] else 0, "", ""))[1], env={}, home=home)
                self.assertEqual((rst_dedup["restarted"], rst_dedup["method"], rst_dedup["launchd_domain"], dedup_cmds), (True, "kickstart", gui_domain, [["launchctl", "kickstart", "-k", gui_target], ["launchctl", "bootout", user_target], ["launchctl", "print", user_target], ["launchctl", "print", user_target]]))
                legacy_pl = {k: v for k, v in pl.items() if k != "LimitLoadToSessionType"}
                pl_path.write_bytes(plistlib.dumps(legacy_pl, fmt=plistlib.FMT_XML, sort_keys=True))
                os.chmod(pl_path, 0o600)
                rst_boot = worker_service.run_worker_service_restart(no_launchctl=False, run=lambda a, **_kw: subprocess.CompletedProcess(a, 0 if a == ["launchctl", "bootstrap", user_domain, str(pl_path)] else (112 if a == ["launchctl", "print", gui_domain] else (125 if gui_domain in " ".join(a) else 113)), "", "Could not find domain" if a == ["launchctl", "print", gui_domain] else ("Domain does not support specified action" if gui_domain in " ".join(a) else "not loaded")), env={}, home=home)
                self.assertEqual((rst_boot["restarted"], rst_boot["method"], rst_boot["launchd_domain"], plistlib.loads(pl_path.read_bytes())["LimitLoadToSessionType"], stat.S_IMODE(os.lstat(pl_path).st_mode)), (True, "bootstrap", user_domain, ["Aqua", "Background"], 0o600))
                # Remove boots out both gui/<uid> and user/<uid> cleanly over headless SSH, while failing closed on real user/<uid> errors.
                self.assertRaisesRegex(worker_service.WorkerServiceError, "permission denied", worker_service.run_worker_service_remove, no_launchctl=False, run=lambda a, **_kw: subprocess.CompletedProcess(a, 112 if a == ["launchctl", "print", gui_domain] else (5 if a[-1] == gui_target else 1), "", "Could not find domain" if a == ["launchctl", "print", gui_domain] else ("Input/output error" if a[-1] == gui_target else "permission denied")), env={}, home=home)
                rem_cmds: list[list[str]] = []
                rem = worker_service.run_worker_service_remove(no_launchctl=False, run=lambda a, **_kw: (rem_cmds.append(list(a)), subprocess.CompletedProcess(a, 112 if a == ["launchctl", "print", gui_domain] else (5 if a[-1] == gui_target else 0), "", "Could not find domain" if a == ["launchctl", "print", gui_domain] else ("Input/output error" if a[-1] == gui_target else "")))[1], env={}, home=home)
                self.assertEqual((rem["ok"], rem["plist_removed"], rem_cmds, pl_path.exists()), (True, True, [["launchctl", "bootout", gui_target], ["launchctl", "print", gui_domain], ["launchctl", "bootout", user_target]], False))

    def test_pair_dry_run_apply_railway_sync_and_no_secret_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, cfg_dir = Path(tmp), Path(tmp) / ".config/code-mower"
            cfg_dir.mkdir(parents=True, mode=0o700)
            (cfg_dir / "fleet.json").write_text(json.dumps({"cloud_gate_url": "https://gate.example.com"}), encoding="utf-8")
            seen_reqs: list[tuple[str, dict[str, str]]] = []
            readyz_ok = json.dumps({"schema": "code_mower.githubAppHealth.v1", "status": "ok", "worker_pool": {"online_workers": 0}}).encode()
            status_ok = json.dumps({"schema": "code_mower.workerStatus.v1", "workers": [{"worker_id": "w1", "stale": False}], "queue": {"queued": 0}, "policy_count": 3}).encode()
            rw_domains = json.dumps({"serviceDomains": [], "customDomains": [{"domain": "GATE.EXAMPLE.COM"}]})
            synced = [False]
            def fake_http(url: str, headers: dict[str, str], _timeout: float) -> tuple[int | None, bytes, str | None]:
                seen_reqs.append((url, dict(headers)))
                if url.endswith("/readyz"): return 200, readyz_ok, None  # noqa: E701
                if url.endswith("/worker/status"): return (200, status_ok, None) if synced[0] else (404, b'{"error":"not_found"}', None)  # noqa: E701
                raise AssertionError(f"unexpected url: {url}")
            # --sync-railway requires explicit --railway-service and --railway-env (no ambient Railway deployment writes).
            self.assertRaisesRegex(worker_service.WorkerServiceError, "--railway-service and --railway-env", worker_service.run_worker_pair, sync_railway=True, env={}, home=home)
            dry = worker_service.run_worker_pair(railway_service="cloud-gate", railway_env="production", sync_railway=True, apply=False, skip_smoke=True, no_launchctl=True, env={}, home=home, http_get=fake_http)
            self.assertEqual((dry["ok"], dry["dry_run"], dry["paired"], dry["control_plane_url"], dry["token_action"], dry["railway_sync"]["applied"], dry["railway_hint"], dry["control_plane"]["readyz"]["ok"], dry["control_plane"]["worker_status"]), (True, True, False, "https://gate.example.com", "generated", False, None, True, None))
            self.assertEqual(dry["railway_sync"]["command"], ["railway", "variable", "set", "CODE_MOWER_WORKER_TOKEN", "--stdin", "--service", "cloud-gate", "--environment", "production"])
            self.assertTrue(len(seen_reqs) == 1 and "Authorization" not in seen_reqs[0][1] and not (cfg_dir / "worker.env").exists() and not (home / worker_service.DEFAULT_PLIST_REL).exists())
            self.assertIn("Paired: False", worker_service.render_worker_text(dry))
            # Dry-run without --railway-service/--railway-env or active token file never emits a placeholder or untargeted Railway command.
            dry_no_rw = worker_service.run_worker_pair(apply=False, env={}, home=home, http_get=fake_http)
            self.assertIsNone(dry_no_rw["railway_hint"])
            # Bootstrap (--sync-railway --rotate-token on 404 with worker_pool present): verifies Railway service domain, writes 0600 env first, pushes token on stdin, verifies GET /worker/status Bearer auth, installs plist, runs smoke.
            seen_reqs.clear()
            seen_runs: list[tuple[list[str], object]] = []
            def fake_run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
                if argv[:2] == ["launchctl", "print"]: return subprocess.CompletedProcess(argv, 113, "", "not loaded")  # noqa: E701
                seen_runs.append((list(argv), kw.get("input")))
                if argv[:3] == ["railway", "domain", "list"]: return subprocess.CompletedProcess(argv, 0, rw_domains, "")  # noqa: E701
                if argv[:3] == ["railway", "variable", "set"]: synced[0] = True; return subprocess.CompletedProcess(argv, 0, "updated", "")  # noqa: E701, E702
                if argv[0] == "claude": return subprocess.CompletedProcess(argv, 0, json.dumps({"result": "ok", "is_error": False}), "")  # noqa: E701
                if argv[0] == "codex": return subprocess.CompletedProcess(argv, 0, "codex 0.25.0\n" if argv[1] == "--version" else "ok\n", "")  # noqa: E701
                raise AssertionError(f"unexpected argv: {argv}")
            applied = worker_service.run_worker_pair(railway_service="cloud-gate", railway_env="production", sync_railway=True, rotate_token=True, lanes="codex,claude", concurrency=3, apply=True, skip_smoke=False, no_launchctl=True, run=fake_run, env={"PATH": "/usr/bin:/bin"}, home=home, http_get=fake_http)
            env_path, pl_path = cfg_dir / "worker.env", home / worker_service.DEFAULT_PLIST_REL
            saved_tok = worker.load_worker_env(env_path, env={})[worker.WORKER_TOKEN_ENV_KEY]
            self.assertEqual((applied["ok"], applied["paired"], applied["dry_run"], applied["railway_sync"]["applied"], applied["railway_sync"]["verified_host"], applied["railway_hint"], applied["smoke"]["ok"], stat.S_IMODE(os.lstat(env_path).st_mode), pl_path.exists()), (True, True, False, True, "gate.example.com", None, True, 0o600, True))
            self.assertTrue(any(u.endswith("/worker/status") and h.get("Authorization") == f"Bearer {saved_tok}" for u, h in seen_reqs))
            rw_calls = [(a, inp) for a, inp in seen_runs if a[:3] == ["railway", "variable", "set"]]
            self.assertEqual(rw_calls, [(["railway", "variable", "set", "CODE_MOWER_WORKER_TOKEN", "--stdin", "--service", "cloud-gate", "--environment", "production"], saved_tok)])
            self.assertTrue(any(a == ["railway", "domain", "list", "--service", "cloud-gate", "--environment", "production", "--json"] for a, _ in seen_runs))
            self.assertTrue(all(saved_tok not in txt for txt in (json.dumps(applied), worker_service.render_worker_text(applied), " ".join(rw_calls[0][0]))))
            # Smoke failure renders failed provider reason in human text output.
            bad_smoke = worker_service.run_worker_pair(lanes="claude", apply=True, skip_smoke=False, no_launchctl=True, run=lambda a, **_kw: subprocess.CompletedProcess(a, 113, "", "not loaded") if a[:2] == ["launchctl", "print"] else subprocess.CompletedProcess(a, 1, "", "auth expired"), env={"PATH": "/usr/bin:/bin"}, home=home, http_get=fake_http)
            self.assertTrue(not bad_smoke["ok"] and not bad_smoke["paired"] and "Smoke: failed" in worker_service.render_worker_text(bad_smoke) and "- claude:" in worker_service.render_worker_text(bad_smoke))
            # Re-running --sync-railway when already paired verifies Railway domain and skips redundant railway variable set.
            rerun_sets: list[list[str]] = []
            rerun = worker_service.run_worker_pair(railway_service="cloud-gate", railway_env="production", sync_railway=True, apply=True, skip_smoke=True, no_launchctl=True, run=lambda a, **_kw: subprocess.CompletedProcess(a, 113, "", "not loaded") if a[:2] == ["launchctl", "print"] else (subprocess.CompletedProcess(a, 0, rw_domains, "") if a[:3] == ["railway", "domain", "list"] else (rerun_sets.append(list(a)), subprocess.CompletedProcess(a, 0, "", ""))[1]), env={}, home=home, http_get=fake_http)
            self.assertTrue(rerun["ok"] and rerun["paired"] and rerun["railway_sync"]["skipped"] == "already_paired" and not rerun_sets)
            # Local write failure never invokes railway variable set; Railway failure keeps saved worker.env (never drops a potentially applied token) and never leaks stderr.
            rw_set_invoked: list[list[str]] = []
            with mock.patch.object(worker_service, "_write_worker_env_atomic", side_effect=worker_service.WorkerServiceError("disk full")):
                self.assertRaisesRegex(worker_service.WorkerServiceError, "disk full", worker_service.run_worker_pair, railway_service="cloud-gate", railway_env="production", sync_railway=True, rotate_token=True, apply=True, skip_smoke=True, no_launchctl=True, run=lambda a, **_kw: subprocess.CompletedProcess(a, 113, "", "not loaded") if a[:2] == ["launchctl", "print"] else (subprocess.CompletedProcess(a, 0, rw_domains, "") if a[:3] == ["railway", "domain", "list"] else (rw_set_invoked.append(list(a)), subprocess.CompletedProcess(a, 0, "", ""))[1]), env={}, home=home, http_get=lambda u, _h, _t: (200, readyz_ok, None) if u.endswith("/readyz") else (401, b"", None))
            self.assertEqual(rw_set_invoked, [])
            fail_rw = worker_service.run_worker_pair(railway_service="cloud-gate", railway_env="production", sync_railway=True, rotate_token=True, apply=True, skip_smoke=True, no_launchctl=True, run=lambda a, **_kw: subprocess.CompletedProcess(a, 113, "", "not loaded") if a[:2] == ["launchctl", "print"] else (subprocess.CompletedProcess(a, 0, rw_domains, "") if a[:3] == ["railway", "domain", "list"] else subprocess.CompletedProcess(a, 1, "", "secret-leak-stderr")), env={}, home=home, http_get=lambda u, _h, _t: (200, readyz_ok, None) if u.endswith("/readyz") else (401, b"", None))
            self.assertTrue(not fail_rw["ok"] and not fail_rw["paired"] and fail_rw["env_written"] and "secret-leak-stderr" not in json.dumps(fail_rw) and worker.load_worker_env(env_path, env={})[worker.WORKER_TOKEN_ENV_KEY] != saved_tok)

    def test_pair_auth_mismatch_and_control_plane_failures_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, env_path = Path(tmp), Path(tmp) / ".config/code-mower/worker.env"
            secret = "cmw-secret-auth-mismatch-9999"
            readyz_ok = json.dumps({"schema": "code_mower.githubAppHealth.v1", "status": "ok", "worker_pool": {"online_workers": 0}}).encode()
            readyz_no_store = json.dumps({"schema": "code_mower.githubAppHealth.v1", "status": "ok"}).encode()
            rw_domains = json.dumps({"serviceDomains": [{"domain": "gate.example.com"}], "customDomains": []})
            not_loaded = lambda a, **_kw: subprocess.CompletedProcess(a, 113, "", "not loaded")  # noqa: E731
            # Unverified /readyz (non-Cloud-Gate JSON or 404) never sends Authorization: Bearer to /worker/status.
            for bad_rz in ((404, b'{"error":"not_found"}', None), (200, b'{"status":"ok"}', None)):
                unverified_reqs: list[tuple[str, dict[str, str]]] = []
                def unv_http(u: str, h: dict[str, str], _t: float, _r: tuple[int | None, bytes, str | None] = bad_rz, _reqs: list[tuple[str, dict[str, str]]] = unverified_reqs) -> tuple[int | None, bytes, str | None]:
                    _reqs.append((u, dict(h)))
                    return _r
                rep_unv = worker_service.run_worker_pair(control_plane_url="https://unverified.example.com", token_stdin=True, apply=True, skip_smoke=True, no_launchctl=True, run=not_loaded, env={}, home=home, stdin=io.StringIO(f"{secret}\n"), http_get=unv_http)
                self.assertEqual((rep_unv["ok"], rep_unv["control_plane"]["worker_status"]["status"], len(unverified_reqs)), (False, "skipped", 1))
                self.assertNotIn("Authorization", unverified_reqs[0][1])
            # --sync-railway refuses bootstrapping when /readyz lacks worker_pool (no state store) and when Railway service domain does not match --control-plane-url (never sending Bearer credentials first).
            no_store_sets: list[list[str]] = []
            no_store_rep = worker_service.run_worker_pair(control_plane_url="https://gate.example.com", railway_service="cloud-gate", railway_env="production", sync_railway=True, rotate_token=True, apply=True, skip_smoke=True, no_launchctl=True, run=lambda a, **_kw: subprocess.CompletedProcess(a, 113, "", "not loaded") if a[:2] == ["launchctl", "print"] else (subprocess.CompletedProcess(a, 0, rw_domains, "") if a[:3] == ["railway", "domain", "list"] else (no_store_sets.append(list(a)), subprocess.CompletedProcess(a, 0, "", ""))[1]), env={}, home=home, http_get=lambda u, _h, _t: (200, readyz_no_store, None) if u.endswith("/readyz") else (404, b"", None))
            self.assertTrue(not no_store_rep["ok"] and not no_store_rep["env_written"] and not no_store_sets and "worker_pool" in no_store_rep["error"] and "CODE_MOWER_GATE_STATE_DB" in no_store_rep["remediation"] and not env_path.exists())
            for dom_proc in (subprocess.CompletedProcess(["railway"], 0, json.dumps({"serviceDomains": [{"domain": "other-svc.up.railway.app"}], "customDomains": []}), ""), subprocess.CompletedProcess(["railway"], 1, "", "not linked"), subprocess.CompletedProcess(["railway"], 0, "not-json", "")):
                wrong_dom_sets, wrong_dom_http = [], []
                w_rep = worker_service.run_worker_pair(control_plane_url="https://gate.example.com", railway_service="wrong-svc", railway_env="production", sync_railway=True, rotate_token=True, apply=True, skip_smoke=True, no_launchctl=True, run=lambda a, _dp=dom_proc, _ws=wrong_dom_sets, **_kw: subprocess.CompletedProcess(a, 113, "", "not loaded") if a[:2] == ["launchctl", "print"] else (_dp if a[:3] == ["railway", "domain", "list"] else (_ws.append(list(a)), subprocess.CompletedProcess(a, 0, "", ""))[1]), env={}, home=home, http_get=lambda u, _h, _t, _wh=wrong_dom_http: (_wh.append(u), (200, readyz_ok, None))[1])
                self.assertTrue(not w_rep["ok"] and not w_rep["env_written"] and not wrong_dom_sets and not wrong_dom_http and not env_path.exists() and "refusing --sync-railway" in w_rep["error"])
            # --sync-railway without --rotate-token refuses on both 401 and ambiguous 404 (prevents unconsented shared token replacement).
            for blocked_code in (401, 404):
                busy_sets: list[list[str]] = []
                busy_rep = worker_service.run_worker_pair(control_plane_url="https://gate.example.com", railway_service="cloud-gate", railway_env="production", sync_railway=True, apply=True, skip_smoke=True, no_launchctl=True, run=lambda a, _br=busy_sets, **_kw: subprocess.CompletedProcess(a, 113, "", "not loaded") if a[:2] == ["launchctl", "print"] else (subprocess.CompletedProcess(a, 0, rw_domains, "") if a[:3] == ["railway", "domain", "list"] else (_br.append(list(a)), subprocess.CompletedProcess(a, 0, "", ""))[1]), env={}, home=home, http_get=lambda u, _h, _t, _c=blocked_code: (200, readyz_ok, None) if u.endswith("/readyz") else (_c, b"", None))
                self.assertTrue(not busy_rep["ok"] and not busy_rep["env_written"] and not busy_sets and not env_path.exists() and busy_rep["railway_hint"] is None and "--rotate-token" in busy_rep["remediation"])
            for code in (401, 403):
                def mismatch_http(url: str, _h: dict[str, str], _t: float, _c: int = code) -> tuple[int | None, bytes, str | None]:
                    return (200, readyz_ok, None) if url.endswith("/readyz") else (_c, b'{"error":"unauthorized"}', None)
                rep = worker_service.run_worker_pair(control_plane_url="https://gate.example.com", token_stdin=True, apply=True, skip_smoke=True, no_launchctl=True, run=not_loaded, env={}, home=home, stdin=io.StringIO(f"{secret}\n"), http_get=mismatch_http)
                rendered = worker_service.render_worker_text(rep)
                self.assertEqual((rep["ok"], rep["paired"], rep["env_written"], rep["railway_hint"], rep["control_plane"]["worker_status"]["status"], rep["control_plane"]["worker_status"]["http_status"]), (False, False, False, None, "auth_mismatch", code))
                self.assertTrue(not env_path.exists() and not (home / worker_service.DEFAULT_PLIST_REL).exists() and "remediation:" in rendered and "--rotate-token" in rep["remediation"] and "worker.env" not in rep["remediation"] and "printf" not in rep["remediation"])
                self.assertTrue(secret not in json.dumps(rep) and secret not in rendered)
            # When --sync-railway --rotate-token pushed a fresh token and Cloud Gate still returns 401 or 404 (redeploy pending), worker.env IS preserved and retry preserves worker options.
            for pending_code in (401, 404):
                if env_path.exists(): env_path.unlink()  # noqa: E701
                redeploy_rep = worker_service.run_worker_pair(control_plane_url="https://gate.example.com", lanes="codex", concurrency=2, railway_service="cloud-gate", railway_env="production", sync_railway=True, rotate_token=True, apply=True, skip_smoke=True, no_launchctl=True, run=lambda a, **_kw: subprocess.CompletedProcess(a, 113, "", "not loaded") if a[:2] == ["launchctl", "print"] else (subprocess.CompletedProcess(a, 0, rw_domains, "") if a[:3] == ["railway", "domain", "list"] else subprocess.CompletedProcess(a, 0, "", "")), env={}, home=home, http_get=lambda u, _h, _t, _c=pending_code: (200, readyz_ok, None) if u.endswith("/readyz") else (_c, b"", None))
                pushed_tok = worker.load_worker_env(env_path, env={})[worker.WORKER_TOKEN_ENV_KEY]
                self.assertTrue(not redeploy_rep["ok"] and not redeploy_rep["paired"] and redeploy_rep["env_written"] and redeploy_rep.get("redeploy_pending") is True and "--lanes codex --concurrency 2" in redeploy_rep["remediation"] and not (home / worker_service.DEFAULT_PLIST_REL).exists() and pushed_tok not in json.dumps(redeploy_rep))
            # Pre-existing unmanaged worker.env (no matching LaunchAgent plist) refuses token overwrite (protects external/custom-labeled LaunchAgents).
            self.assertRaisesRegex(worker_service.WorkerServiceError, "unmanaged", worker_service.run_worker_pair, control_plane_url="https://gate.example.com", token_stdin=True, apply=True, skip_smoke=True, no_launchctl=True, run=not_loaded, env={}, home=home, stdin=io.StringIO(f"{secret}\n"), http_get=lambda _u, _h, _t: (200, readyz_ok, None))
            # Unsaved --token-file and --token-stdin sources are preserved in retry remediation on transient failure.
            (retry_tok := home / "retry.tok").write_text(f"{secret}\n", encoding="utf-8"); os.chmod(retry_tok, 0o600)  # noqa: E702
            rf_rep = worker_service.run_worker_pair(control_plane_url="https://gate.example.com", env_file=home / "fresh.env", token_file=retry_tok, apply=True, skip_smoke=True, no_launchctl=True, run=not_loaded, env={}, home=home, http_get=lambda _u, _h, _t: (503, b"", None))
            rs_rep = worker_service.run_worker_pair(control_plane_url="https://gate.example.com", env_file=home / "fresh.env", token_stdin=True, apply=True, skip_smoke=True, no_launchctl=True, run=not_loaded, env={}, home=home, stdin=io.StringIO(f"{secret}\n"), http_get=lambda _u, _h, _t: (503, b"", None))
            self.assertTrue(f"--token-file {retry_tok}" in rf_rep["remediation"] and "--token-stdin" in rs_rep["remediation"] and "re-supplying the same token on stdin" in rs_rep["remediation"])
            # Existing worker.env refuses retargeting to a different URL (even with --token-stdin); custom --plist-path sharing default plist's worker.env, unreadable default plist, and active custom LaunchAgent loaded in launchd all fail closed (even with --no-launchctl).
            self.assertRaisesRegex(worker_service.WorkerServiceError, "different control-plane URL", worker_service.run_worker_pair, control_plane_url="https://other.example.com", apply=True, skip_smoke=True, no_launchctl=True, run=not_loaded, env={}, home=home, http_get=lambda _u, _h, _t: (200, readyz_ok, None))
            self.assertRaisesRegex(worker_service.WorkerServiceError, "different control-plane URL", worker_service.run_worker_pair, control_plane_url="https://other.example.com", token_stdin=True, apply=True, skip_smoke=True, no_launchctl=True, run=not_loaded, env={}, home=home, stdin=io.StringIO(f"{secret}\n"), http_get=lambda _u, _h, _t: (200, readyz_ok, None))
            worker_service.run_worker_service_install(env_file=env_path, control_plane_url="https://gate.example.com", no_launchctl=True, env={}, home=home)
            self.assertRaisesRegex(worker_service.WorkerServiceError, "already uses", worker_service.run_worker_pair, control_plane_url="https://gate.example.com", plist_path=home / "custom.plist", token_stdin=True, apply=True, skip_smoke=True, no_launchctl=True, run=not_loaded, env={}, home=home, stdin=io.StringIO(f"{secret}\n"), http_get=lambda _u, _h, _t: (200, readyz_ok, None))
            with mock.patch.object(worker_service.sys, "platform", "darwin"):
                self.assertRaisesRegex(worker_service.WorkerServiceError, "already loaded", worker_service.run_worker_pair, control_plane_url="https://gate.example.com", token_stdin=True, apply=True, skip_smoke=True, no_launchctl=False, run=lambda a, **_kw: subprocess.CompletedProcess(a, 0, "state = running\n", ""), env={}, home=home, stdin=io.StringIO(f"{secret}\n"), http_get=lambda _u, _h, _t: (200, readyz_ok, None))
                self.assertRaisesRegex(worker_service.WorkerServiceError, "without verifiable arguments", worker_service.run_worker_pair, control_plane_url="https://gate.example.com", token_stdin=True, apply=True, skip_smoke=True, no_launchctl=False, run=lambda a, **_kw: subprocess.CompletedProcess(a, 0, f"state = running\n\tpath = {home / worker_service.DEFAULT_PLIST_REL}\n", ""), env={}, home=home, stdin=io.StringIO(f"{secret}\n"), http_get=lambda _u, _h, _t: (200, readyz_ok, None))
                self.assertRaisesRegex(worker_service.WorkerServiceError, "different arguments", worker_service.run_worker_pair, control_plane_url="https://gate.example.com", token_stdin=True, apply=True, skip_smoke=True, no_launchctl=False, run=lambda a, **_kw: subprocess.CompletedProcess(a, 0, f"state = running\n\tpath = {home / worker_service.DEFAULT_PLIST_REL}\n\targuments = {{\n\t\t--control-plane-url\n\t\thttps://other.example.com\n\t}}\n", ""), env={}, home=home, stdin=io.StringIO(f"{secret}\n"), http_get=lambda _u, _h, _t: (200, readyz_ok, None))
            # Direct code-mower doctor, direct workers with distinct explicit --env-file, and unrelated shell LaunchAgents do NOT block pairing; direct default-env workers, relative --env-file, symlinked worker plists, and shell-wrapped code-mower LaunchAgents fail closed.
            la_dir = (home / worker_service.DEFAULT_PLIST_REL).parent
            for ok_prog in (["/opt/homebrew/bin/code-mower", "doctor", "--fleet"], ["/usr/bin/env", "-u", "FOO", "code-mower", "doctor"], ["/bin/sh", "-c", "code-mower doctor --fleet >> /tmp/doc.log"], ["/bin/sh", "-c", 'FOO=1 code-mower doctor >> "$HOME/.local/state/code-mower/doctor.log"'], ["/bin/sh", "-c", 'env FOO=1 code-mower doctor --fleet >> "$HOME/doc.log"'], ["/bin/sh", "-c", '/usr/bin/env FOO=1 code-mower doctor --fleet >> "$HOME/doc.log"'], ["/bin/sh", "-c", 'env -u BAR code-mower doctor --fleet >> "$HOME/doc.log"'], ["/bin/sh", "-c", 'if true; then "$HOME/.local/bin/code-mower" doctor --fleet; fi'], ["/opt/code-mower/bin/python", "/opt/code-mower/supervisor-heartbeat.py"], ["/opt/homebrew/bin/code-mower", "worker", "run", "--env-file", str(home / "other-worker.env")], ["/opt/bin/code-mower-worker.sh", "--env-file", str(home / "other-worker.env")], ["/bin/sh", "-c", "# start celery worker\ncelery -A app worker"], ["/bin/sh", "-c", "# lawn mower\n/usr/local/bin/lawn-mower"]):
                (doc_pl := la_dir / "com.example.doctor.plist").write_bytes(plistlib.dumps({"Label": "com.example.doctor", "ProgramArguments": ok_prog}))
                doc_ok = worker_service.run_worker_pair(control_plane_url="https://gate.example.com", apply=True, skip_smoke=True, no_launchctl=True, run=not_loaded, env={}, home=home, http_get=lambda u, _h, _t: (200, readyz_ok, None) if u.endswith("/readyz") else (404, b"", None))
                self.assertEqual((doc_ok["ok"], doc_ok["control_plane"]["worker_status"]["status"]), (False, "worker_api_disabled"))
                doc_pl.unlink()
            for bad_prog in (["/usr/bin/env", "-u", "FOO", "code-mower", "worker", "run"], ["code-mower", "worker", "--env-file", ".config/code-mower/worker.env"], ["/bin/sh", "-c", "code-mower worker run"], ["/bin/sh", "-c", "sh -c '/opt/bin/code-mower worker --foo /tmp/a'"], ["/bin/sh", "-c", "if true; then code-mower worker --env-file ~/other; fi"], ["/bin/sh", "-c", "uvx code-mower@latest worker"], ["/bin/zsh", "-lc", "ENV=1 python3 -m code_mower.cli worker run"], ["/bin/sh", "-c", 'code-m"o"wer "wor"ker run'], ["/bin/sh", "-c", 'code-mower doctor; code-mower "$CMD"'], ["/bin/sh", "-c", 'code-mower work"${X}"'], ["/bin/sh", "-c", 'DIR=/repo/code-mower run "$CMD"'], ["/bin/sh", "-c", 'cd /repo/code-mower doctor && "$CMD"'], ["/bin/sh", "-c", '${BIN:-code-mower} "$SUB"'], ["/bin/sh", "-c", '${BIN-code-mower} "$SUB"']):
                (sib_pl := la_dir / "com.example.shell.plist").write_bytes(plistlib.dumps({"Label": "com.example.shell", "ProgramArguments": bad_prog}))
                self.assertRaisesRegex(worker_service.WorkerServiceError, "already uses", worker_service.run_worker_pair, control_plane_url="https://gate.example.com", token_stdin=True, apply=True, skip_smoke=True, no_launchctl=True, run=not_loaded, env={}, home=home, stdin=io.StringIO(f"{secret}\n"), http_get=lambda _u, _h, _t: (200, readyz_ok, None))
                sib_pl.unlink()
            (rel_sh := la_dir / "com.example.rel-sh.plist").write_bytes(plistlib.dumps({"Label": "com.example.rel-sh", "ProgramArguments": ["/bin/sh", "-c", "if true; then code-mower worker --env-file ./custom.env; fi"]}))
            self.assertRaisesRegex(worker_service.WorkerServiceError, "already uses", worker_service.run_worker_pair, control_plane_url="https://gate.example.com", env_file=home / "custom.env", token_stdin=True, apply=True, skip_smoke=True, no_launchctl=True, run=not_loaded, env={}, home=home, stdin=io.StringIO(f"{secret}\n"), http_get=lambda _u, _h, _t: (200, readyz_ok, None))
            rel_sh.unlink()
            (prog_pl := la_dir / "com.example.prog.plist").write_bytes(plistlib.dumps({"Label": "com.example.prog", "Program": "/opt/homebrew/bin/code-mower", "ProgramArguments": ["code-mower", "worker", "run"]}))
            self.assertRaisesRegex(worker_service.WorkerServiceError, "already uses", worker_service.run_worker_pair, control_plane_url="https://gate.example.com", token_stdin=True, apply=True, skip_smoke=True, no_launchctl=True, run=not_loaded, env={}, home=home, stdin=io.StringIO(f"{secret}\n"), http_get=lambda _u, _h, _t: (200, readyz_ok, None))
            prog_pl.unlink()
            (ext_pl := home / "external-worker.plist").write_bytes(plistlib.dumps({"Label": "com.example.sym", "ProgramArguments": ["/bin/sh", "-c", f"code-mower worker run --env-file {env_path}"]}))
            (sym_pl := la_dir / "com.example.sym-worker.plist").symlink_to(ext_pl)
            self.assertRaisesRegex(worker_service.WorkerServiceError, "already uses", worker_service.run_worker_pair, control_plane_url="https://gate.example.com", token_stdin=True, apply=True, skip_smoke=True, no_launchctl=True, run=not_loaded, env={}, home=home, stdin=io.StringIO(f"{secret}\n"), http_get=lambda _u, _h, _t: (200, readyz_ok, None))
            sym_pl.unlink()
            # When existing_pl points to an old env_file and --sync-railway --rotate-token writes a new env_file with redeploy pending, retry chains `worker service install && worker pair --apply` and both succeed; sibling plist for worker.env.staging does NOT collide with worker.env.
            (stg_pl := la_dir / "com.example.staging.plist").write_bytes(plistlib.dumps({"Label": "com.example.staging", "ProgramArguments": ["/opt/homebrew/bin/code-mower", "worker", "run", "--env-file", f"{env_path}.staging"]}))
            new_env = home / "new-worker.env"
            redeploy_swap = worker_service.run_worker_pair(control_plane_url="https://gate.example.com", env_file=new_env, plist_path=home / worker_service.DEFAULT_PLIST_REL, railway_service="cloud-gate", railway_env="production", sync_railway=True, rotate_token=True, apply=True, skip_smoke=True, no_launchctl=True, run=lambda a, **_kw: subprocess.CompletedProcess(a, 113, "", "not loaded") if a[:2] == ["launchctl", "print"] else (subprocess.CompletedProcess(a, 0, rw_domains, "") if a[:3] == ["railway", "domain", "list"] else subprocess.CompletedProcess(a, 0, "", "")), env={}, home=home, http_get=lambda u, _h, _t: (200, readyz_ok, None) if u.endswith("/readyz") else (401, b"", None))
            stg_pl.unlink()
            self.assertTrue(redeploy_swap.get("redeploy_pending") and "code-mower worker service install" in redeploy_swap["remediation"] and " && code-mower worker pair " in redeploy_swap["remediation"])
            inst_str, pair_str = redeploy_swap["remediation"].split("`")[1].split(" && ", 1)
            status_200 = json.dumps({"schema": "code_mower.workerStatus.v1", "workers": [], "queue": {}}).encode()
            with redirect_stdout(io.StringIO()), mock.patch.dict(os.environ, {"HOME": str(home)}), mock.patch.object(worker_service, "_default_http_get", side_effect=lambda u, _h, _t: (200, readyz_ok, None) if u.endswith("/readyz") else (200, status_200, None)), mock.patch.object(worker_service.subprocess, "run", side_effect=not_loaded):
                self.assertEqual(cli.main(shlex.split(inst_str)[1:]), 0)
                self.assertEqual(cli.main(shlex.split(pair_str)[1:]), 0)
            self.assertEqual(worker_service._plist_flag(plistlib.loads((home / worker_service.DEFAULT_PLIST_REL).read_bytes())["ProgramArguments"], "--env-file"), str(new_env))
            new_env.unlink()
            worker_service.run_worker_service_install(env_file=env_path, control_plane_url="https://gate.example.com", no_launchctl=True, env={}, home=home)
            (def_pl_p := home / worker_service.DEFAULT_PLIST_REL).write_text("not-valid-plist", encoding="utf-8")
            self.assertRaises(worker_service.WorkerServiceError, worker_service.run_worker_pair, control_plane_url="https://gate.example.com", plist_path=home / "custom.plist", token_stdin=True, apply=True, skip_smoke=True, no_launchctl=True, run=not_loaded, env={}, home=home, stdin=io.StringIO(f"{secret}\n"), http_get=lambda _u, _h, _t: (200, readyz_ok, None))
            def_pl_p.unlink()
            # Pre-existing worker.env with token but no recorded URL refuses overwrite with --token-stdin or --rotate-token when no matching plist exists.
            (no_url_env := home / "nourl.env").write_text("CODE_MOWER_WORKER_TOKEN=cmw-legacy-tok\n", encoding="utf-8"); os.chmod(no_url_env, 0o600)  # noqa: E702
            self.assertRaisesRegex(worker_service.WorkerServiceError, "without a recorded control-plane URL", worker_service.run_worker_pair, env_file=no_url_env, control_plane_url="https://gate.example.com", token_stdin=True, apply=True, skip_smoke=True, no_launchctl=True, run=not_loaded, env={}, home=home, stdin=io.StringIO(f"{secret}\n"), http_get=lambda _u, _h, _t: (200, readyz_ok, None))
            self.assertRaisesRegex(worker_service.WorkerServiceError, "without a recorded control-plane URL", worker_service.run_worker_pair, env_file=no_url_env, control_plane_url="https://gate.example.com", rotate_token=True, apply=True, skip_smoke=True, no_launchctl=True, run=not_loaded, env={}, home=home, http_get=lambda _u, _h, _t: (200, readyz_ok, None))
            with mock.patch.object(worker_service.sys, "platform", "darwin"):
                for no_lc in (False, True):
                    self.assertRaisesRegex(worker_service.WorkerServiceError, "already loaded", worker_service.run_worker_pair, control_plane_url="https://gate.example.com", env_file=home / "fresh.env", token_stdin=True, apply=True, skip_smoke=True, no_launchctl=no_lc, run=lambda a, **_kw: subprocess.CompletedProcess(a, 0, "state = running\n\tpath = /tmp/other-custom.plist\n", ""), env={}, home=home, stdin=io.StringIO(f"{secret}\n"), http_get=lambda _u, _h, _t: (200, readyz_ok, None))
            # Unhealthy /readyz in dry-run and 404 /worker/status in apply both fail closed.
            bad_dry = worker_service.run_worker_pair(control_plane_url="https://gate.example.com", apply=False, env={}, home=home, http_get=lambda _u, _h, _t: (503, b"", None))
            self.assertTrue(not bad_dry["ok"] and bad_dry["control_plane"]["readyz"]["http_status"] == 503)
            disabled = worker_service.run_worker_pair(control_plane_url="https://gate.example.com", env_file=home / "fresh.env", apply=True, skip_smoke=True, no_launchctl=True, run=not_loaded, env={}, home=home, http_get=lambda u, _h, _t: (200, readyz_ok, None) if u.endswith("/readyz") else (404, b"", None))
            self.assertEqual((disabled["ok"], disabled["control_plane"]["worker_status"]["status"]), (False, "worker_api_disabled"))

    def test_pair_token_sources_validation_and_cli_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            tok_file = home / "worker.token"
            tok_file.write_text("cmw-file-token-0001\n", encoding="utf-8")
            os.chmod(tok_file, 0o644)
            self.assertRaisesRegex(worker_service.WorkerServiceError, "unsafe owner/mode", worker_service.run_worker_pair, token_file=tok_file, env={}, home=home)
            os.chmod(tok_file, 0o600)
            (tok_link := home / "tok.link").symlink_to(tok_file)
            self.assertRaisesRegex(worker_service.WorkerServiceError, "symlink", worker_service.run_worker_pair, token_file=tok_link, env={}, home=home)
            for bad_content in ("", "line1\nline2\n", "has space\n", "bad\rtok\n"):
                (bad_f := home / "bad.tok").write_text(bad_content, encoding="utf-8"); os.chmod(bad_f, 0o600)  # noqa: E702
                self.assertRaises(worker_service.WorkerServiceError, worker_service.run_worker_pair, token_file=bad_f, env={}, home=home)
                self.assertRaises(worker_service.WorkerServiceError, worker_service.run_worker_pair, token_stdin=True, stdin=io.StringIO(bad_content), env={}, home=home)
            self.assertRaisesRegex(worker_service.WorkerServiceError, "at most one", worker_service.run_worker_pair, token_file=tok_file, token_stdin=True, env={}, home=home)
            self.assertRaisesRegex(worker_service.WorkerServiceError, "invalid --railway-service", worker_service.run_worker_pair, railway_service="-bad", env={}, home=home)
            self.assertRaisesRegex(worker_service.WorkerServiceError, "invalid --railway-env", worker_service.run_worker_pair, railway_env="prod;id", env={}, home=home)
            readyz_ok = json.dumps({"schema": "code_mower.githubAppHealth.v1", "status": "ok"}).encode()
            status_ok = json.dumps({"schema": "code_mower.workerStatus.v1", "workers": [], "queue": {}}).encode()
            env_path, pl_path = home / ".config/code-mower/worker.env", home / worker_service.DEFAULT_PLIST_REL
            with mock.patch.dict(os.environ, {"HOME": str(home)}), mock.patch.object(worker_service, "_default_http_get", side_effect=lambda u, _h, _t: (200, readyz_ok, None) if u.endswith("/readyz") else (200, status_ok, None)), mock.patch.object(worker_service.subprocess, "run", side_effect=lambda a, **_kw: subprocess.CompletedProcess(a, 113, "", "not loaded")):
                with redirect_stdout(buf := io.StringIO()):
                    rc = cli.main(["worker", "pair", "--control-plane-url", "https://gate.example.com", "--token-file", str(tok_file), "--env-file", str(env_path), "--plist-path", str(pl_path), "--no-launchctl", "--json"])
                parsed_dry = json.loads(buf.getvalue())
                self.assertEqual((rc, parsed_dry["action"], parsed_dry["ok"], parsed_dry["dry_run"], parsed_dry["token_action"]), (0, "pair", True, True, "from_file"))
                self.assertNotIn("cmw-file-token-0001", buf.getvalue())
                with redirect_stdout(buf2 := io.StringIO()):
                    rc2 = cli.main(["worker", "pair", "--control-plane-url", "https://gate.example.com", "--token-file", str(tok_file), "--env-file", str(env_path), "--plist-path", str(pl_path), "--apply", "--skip-smoke", "--no-launchctl", "--json"])
                parsed_apply = json.loads(buf2.getvalue())
                self.assertEqual((rc2, parsed_apply["ok"], parsed_apply["paired"], worker.load_worker_env(env_path, env={})[worker.WORKER_TOKEN_ENV_KEY]), (0, True, True, "cmw-file-token-0001"))
                self.assertNotIn("cmw-file-token-0001", buf2.getvalue())

    def test_service_status_check_control_plane_and_auth_ready_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h, url, hp = Path(tmp), "https://gate.example.invalid", []
            worker_service.run_worker_init(control_plane_url=url, apply=True, skip_smoke=True, no_launchctl=True, home=h)
            pl_path, env_path = h / worker_service.DEFAULT_PLIST_REL, h / ".config/code-mower/worker.env"
            pl = plistlib.loads(pl_path.read_bytes())
            pl["ProgramArguments"].extend(["--worker-id", " w-mac-1 "])
            pl_path.write_bytes(plistlib.dumps(pl, fmt=plistlib.FMT_XML, sort_keys=True))
            rz_ok = json.dumps({"schema": "code_mower.githubAppHealth.v1", "status": "ok", "version": "3.0.0"}).encode()
            ws_ok = json.dumps({"schema": "code_mower.workerStatus.v1", "workers": [{"worker_id": "w-mac-1", "version": "3.0.0", "lanes": ["codex", "claude"], "last_seen_at": 123.5, "active_jobs": 0, "stale": False}], "queue": {}, "policy_count": 2}).encode()
            def ok_http(u: str, hdrs: dict[str, str], _t: float) -> tuple[int, bytes, str | None]:
                hp.append((u, "Authorization" in hdrs))
                return (200, rz_ok, None) if u.endswith("/readyz") else (200, ws_ok, None)
            cp_ok = worker_service.run_worker_service_status(check_control_plane=True, control_plane_url=url, no_launchctl=True, home=h, http_get=ok_http)
            cp_rz503 = worker_service.run_worker_service_status(check_control_plane=True, control_plane_url=url, no_launchctl=True, home=h, http_get=lambda _u, _h, _t: (503, b"", None))
            self.assertEqual((cp_ok["ok"], cp_ok["control_plane_auth_ready"], cp_ok["control_plane_checked"], cp_ok["control_plane_ok"], cp_ok["worker_id"], cp_ok["control_plane"]["readyz"]["version"], cp_ok["control_plane"]["worker_status"]["worker_online"], cp_ok["control_plane"]["worker_status"]["worker_lanes"], cp_ok["control_plane"]["worker_status"]["worker_active_jobs"], "Control plane: ok" in worker_service.render_worker_text(cp_ok), cp_rz503["ok"], "HTTP 503" in cp_rz503["control_plane_error"]), (True, True, True, True, "w-mac-1", "3.0.0", True, ["codex", "claude"], 0, True, False, True))
            with mock.patch.object(worker_service, "_default_http_get", side_effect=ok_http), redirect_stdout(out := io.StringIO()):
                rc = cli.main(["worker", "service", "status", "--check-control-plane", "--control-plane-url", url, "--env-file", str(env_path), "--plist-path", str(pl_path), "--no-launchctl", "--json"])
            self.assertEqual((rc, json.loads(out.getvalue())["control_plane_ok"]), (0, True))
            hp.clear()
            cp_bad = worker_service.run_worker_service_status(check_control_plane=True, control_plane_url="https://[bad", no_launchctl=True, home=h, http_get=ok_http)
            cp_wrong = worker_service.run_worker_service_status(check_control_plane=True, control_plane_url="https://other.example.invalid", no_launchctl=True, home=h, http_get=ok_http)
            worker_service.run_worker_service_install(control_plane_url="https://other.example.invalid", no_launchctl=True, home=h)
            cp_plain = worker_service.run_worker_service_status(no_launchctl=True, home=h)
            cp_conf = worker_service.run_worker_service_status(check_control_plane=True, no_launchctl=True, home=h, http_get=ok_http)
            env_path.write_text(f"CODE_MOWER_WORKER_TOKEN={'x' * 20}\nCODE_MOWER_CLOUD_GATE_URL={url}\n", encoding="utf-8"); os.chmod(env_path, 0o600)  # noqa: E702
            cp_cgonly = worker_service.run_worker_service_status(check_control_plane=True, no_launchctl=True, home=h, http_get=ok_http)
            env_path.write_text(f"CODE_MOWER_WORKER_TOKEN={'x' * 20}\n", encoding="utf-8"); os.chmod(env_path, 0o600)  # noqa: E702
            cp_nourl = worker_service.run_worker_service_status(check_control_plane=True, no_launchctl=True, home=h, http_get=ok_http)
            cp_rem_to: list[float] = []
            self.assertRaisesRegex(worker_service.WorkerServiceError, "invalid --control-plane-url", worker_service.run_worker_service_status, host="ops@mac.local", check_control_plane=True, control_plane_url="http://remote.invalid", run=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not ssh")))
            cp_rem = worker_service.run_worker_service_status(host="ops@mac.local", check_control_plane=True, control_plane_url=url, run=lambda a, **kw: (cp_rem_to.append(float(kw["timeout"])), subprocess.CompletedProcess(a, 1, json.dumps({"action": "service.status", "ok": False, "control_plane_checked": True, "control_plane_ok": False, "control_plane_error": "auth mismatch"}), ""))[1])
            ws_nostale = json.dumps({"schema": "code_mower.workerStatus.v1", "workers": [{"worker_id": "w-mac-1", "version": "3.0.0"}], "queue": {}}).encode()
            cp_nostale = worker_service.verify_control_plane_pairing(url, token="x" * 20, check_auth=True, worker_id="w-mac-1", http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_nostale, None))
            with redirect_stdout(io.StringIO()): rc_emit = worker_service._emit(cp_bad, as_json=True)  # noqa: E701
            self.assertEqual((hp, cp_bad["ok"], cp_bad["control_plane_checked"], cp_bad["control_plane_ok"], "invalid control-plane URL" in cp_bad["control_plane_error"], "Control plane: failed" in worker_service.render_worker_text(cp_bad), rc_emit, cp_wrong["ok"], cp_plain["control_plane_url"], cp_plain["healthy"], cp_plain["control_plane_auth_ready"], cp_plain["control_plane_url_conflict"], cp_conf["ok"], cp_cgonly["ok"], cp_cgonly["control_plane_auth_ready"], cp_nourl["ok"], cp_nourl["control_plane_auth_ready"], cp_rem["ok"], cp_rem["control_plane_ok"], cp_rem["control_plane_error"], cp_rem_to[0] >= worker_service.fleet_exec.SSH_TIMEOUT + 2 * worker.DEFAULT_HTTP_TIMEOUT_SECONDS + 10.0, cp_nostale["worker_status"]["worker_online"], cp_nostale["worker_status"]["online_workers"]), ([], False, True, False, True, True, 1, False, "https://other.example.invalid", True, False, True, False, False, False, False, False, False, False, "auth mismatch", True, False, 0))

    def test_antigravity_macos_ssh_gui_launchd_smoke_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env_path, bin_dir = home / ".config/code-mower/worker.env", home / "bin"
            env_path.parent.mkdir(parents=True, mode=0o700)
            bin_dir.mkdir(mode=0o755)
            agy_bin = bin_dir / "agy"
            agy_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(agy_bin, 0o755)
            env_path.write_text(
                f"PATH={bin_dir}\nCODE_MOWER_WORKER_TOKEN=cmw-tok-ssh\nGITHUB_TOKEN=gh-secret\nGH_TOKEN=gh-secret-2\n"
                "OPENAI_API_KEY=sk-secret\nCODE_MOWER_ALLOW_AMBIENT_ANTIGRAVITY_HOME=1\nCODE_MOWER_ANTIGRAVITY_MODEL=gemini-3.1-pro\n",
                encoding="utf-8",
            )
            os.chmod(env_path, 0o600)
            gui_domain = worker_service._launchd_domain()
            # 1. Without SSH_* env vars on macOS, direct execution is unchanged (no launchctl calls).
            direct_cmds: list[list[str]] = []
            def direct_run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                direct_cmds.append(list(argv))
                return subprocess.CompletedProcess(argv, 0, "agy 1.5.30\n" if "--version" in argv else json.dumps({"status": "SUCCESS", "is_error": False, "result": "ok"}), "")
            with mock.patch.object(worker_service.sys, "platform", "darwin"):
                direct_res = worker_service.run_worker_smoke(lanes="antigravity", env_file=env_path, run=direct_run, env={"PATH": str(bin_dir)}, home=home)
            self.assertTrue(direct_res["ok"] and not any(c[0] == "launchctl" for c in direct_cmds))
            # 2. Over macOS SSH with active gui/<uid>, bootstrap -> poll -> read bounded output -> always bootout (with isolated env file, zero secrets).
            cmds, captured_pl, captured_env, captured_modes = [], [], [], []
            polls = iter(["\tstate = running\n\tpid = 999\n\tlast exit code = (never exited)\n", "\tstate = not running\n\tlast exit code = (never exited)\n", "\tstate = not running\n\truns = 1\n\tlast exit code = 0\n"])
            def gui_ok_run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                cmds.append(list(argv))
                if argv[:2] == ["agy", "--version"]:
                    return subprocess.CompletedProcess(argv, 0, "agy 1.5.30\n", "")
                if argv == ["launchctl", "print", gui_domain]:
                    return subprocess.CompletedProcess(argv, 0, f"{gui_domain} = {{\n}}\n", "")
                if argv[:3] == ["launchctl", "bootstrap", gui_domain]:
                    pl_p = Path(argv[3])
                    pl = plistlib.loads(pl_p.read_bytes())
                    env_p = Path(pl["ProgramArguments"][4])
                    captured_modes.append((stat.S_IMODE(os.lstat(pl_p).st_mode), stat.S_IMODE(os.lstat(env_p).st_mode)))
                    captured_pl.append(pl)
                    captured_env.append(json.loads(env_p.read_text(encoding="utf-8")))
                    Path(pl["StandardOutPath"]).write_text(json.dumps({"status": "SUCCESS", "is_error": False, "result": "ok"}), encoding="utf-8")
                    return subprocess.CompletedProcess(argv, 0, "", "")
                if argv[:2] == ["launchctl", "print"] and argv[2].startswith(f"{gui_domain}/com.codemower.worker.smoke."):
                    return subprocess.CompletedProcess(argv, 0, next(polls), "")
                if argv[:2] == ["launchctl", "bootout"]:
                    return subprocess.CompletedProcess(argv, 0, "", "")
                raise AssertionError(f"unexpected argv: {argv}")
            with mock.patch.object(worker_service.sys, "platform", "darwin"), mock.patch.object(worker_service.time, "sleep"):
                gui_res = worker_service.run_worker_smoke(lanes="antigravity", env_file=env_path, run=gui_ok_run, env={"PATH": str(bin_dir), "SSH_CONNECTION": "10.0.0.1 1234 10.0.0.2 22", "GH_TOKEN": "ambient-gh"}, home=home)
            self.assertEqual((gui_res["ok"], gui_res["checks"][0]["status"], gui_res["checks"][0]["version"], captured_modes), (True, "ok", "1.5.30", [(0o600, 0o600)]))
            pl, child_env_json = captured_pl[0], captured_env[0]
            self.assertTrue(pl["Label"].startswith("com.codemower.worker.smoke.") and pl["RunAtLoad"] is True and pl["KeepAlive"] is False and "EnvironmentVariables" not in pl)
            self.assertEqual((pl["ProgramArguments"][0], pl["ProgramArguments"][1:3], pl["ProgramArguments"][5]), (os.path.abspath(sys.executable), ["-I", "-c"], os.path.abspath(str(agy_bin))))
            self.assertTrue("--sandbox" in pl["ProgramArguments"] and "--model" in pl["ProgramArguments"] and "gemini-3.1-pro" in pl["ProgramArguments"])
            for secret_key in (worker.WORKER_TOKEN_ENV_KEY, "GITHUB_TOKEN", "GH_TOKEN", "OPENAI_API_KEY"):
                self.assertNotIn(secret_key, child_env_json)
            self.assertEqual(cmds[-1], ["launchctl", "bootout", f"{gui_domain}/{pl['Label']}"])
            # 3. Non-zero exit code with auth error returns auth_error; failed bootout fails closed (never silently ok).
            for bo_rc, exit_rc, out_txt, err_txt, want_st in ((0, 1, "", "Error: user not authenticated; please log in\n", "auth_error"), (1, 0, json.dumps({"status": "SUCCESS", "is_error": False, "result": "ok"}), "", "error")):
                run_cmds: list[list[str]] = []
                def _gui_case(argv: list[str], _bo: int = bo_rc, _ex: int = exit_rc, _o: str = out_txt, _e: str = err_txt, _rcmds: list[list[str]] = run_cmds, **_kw: object) -> subprocess.CompletedProcess[str]:
                    _rcmds.append(list(argv))
                    if argv[:2] == ["agy", "--version"]: return subprocess.CompletedProcess(argv, 0, "agy 1.5.30\n", "")  # noqa: E701
                    if argv == ["launchctl", "print", gui_domain]: return subprocess.CompletedProcess(argv, 0, "ok\n", "")  # noqa: E701
                    if argv[:3] == ["launchctl", "bootstrap", gui_domain]:
                        pl_c = plistlib.loads(Path(argv[3]).read_bytes())
                        Path(pl_c["StandardOutPath"]).write_text(_o, encoding="utf-8")
                        Path(pl_c["StandardErrorPath"]).write_text(_e, encoding="utf-8")
                        return subprocess.CompletedProcess(argv, 0, "", "")
                    if argv[:2] == ["launchctl", "print"]: return subprocess.CompletedProcess(argv, 0, f"\tstate = not running\n\tlast exit code = {_ex}\n", "")  # noqa: E701
                    return subprocess.CompletedProcess(argv, _bo, "", "permission denied" if _bo else "")
                with mock.patch.object(worker_service.sys, "platform", "darwin"):
                    c_res = worker_service.run_worker_smoke(lanes="antigravity", env_file=env_path, run=_gui_case, env={"PATH": str(bin_dir), "SSH_CLIENT": "10.0.0.1 1234 22"}, home=home)
                self.assertEqual((c_res["ok"], c_res["checks"][0]["status"], run_cmds[-1][:2]), (False, want_st, ["launchctl", "bootout"]))
            # 4. Timeout cleans up via launchctl bootout and returns status="timeout" (instant via injected clock/sleep).
            to_cmds, now = [], [100.0]
            def fake_sleep(dt: float) -> None: now[0] += max(0.25, dt)  # noqa: E704
            def gui_timeout_run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                to_cmds.append(list(argv))
                if argv[:2] == ["launchctl", "print"] and len(argv[2].split("/")) == 3:
                    return subprocess.CompletedProcess(argv, 0, "\tstate = running\n\tlast exit code = (never exited)\n", "")
                return subprocess.CompletedProcess(argv, 0, "", "")
            (to_tmp := home / "to-tmp").mkdir(mode=0o700)
            to_proc, to_err = worker_service._run_macos_gui_smoke_cmd(["agy", "--print", "Reply with exactly: ok"], run=gui_timeout_run, timeout=0.5, env={"PATH": str(bin_dir), "OPENAI_API_KEY": "sk-direct"}, tmp_dir=to_tmp, started=100.0, isolated_home="ambient", timeout_label=30.0, monotonic=lambda: now[0], sleep=fake_sleep)
            self.assertEqual((to_proc, to_err["status"], to_cmds[-1][:2]), (None, "timeout", ["launchctl", "bootout"]))
            self.assertNotIn("OPENAI_API_KEY", json.loads((to_tmp / "smoke.env.json").read_text(encoding="utf-8")))
            # 5. Unavailable gui/<uid> falls back cleanly to direct runners._exec_smoke_cmd.
            fb_cmds: list[list[str]] = []
            def gui_unavail_run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                fb_cmds.append(list(argv))
                if argv == ["launchctl", "print", gui_domain]: return subprocess.CompletedProcess(argv, 113, "", "Could not find domain")  # noqa: E701
                if argv[0] == "agy": return subprocess.CompletedProcess(argv, 0, "agy 1.5.30\n" if "--version" in argv else json.dumps({"status": "SUCCESS", "is_error": False, "result": "ok"}), "")  # noqa: E701
                raise AssertionError(f"unexpected argv: {argv}")
            with mock.patch.object(worker_service.sys, "platform", "darwin"):
                fb_res = worker_service.run_worker_smoke(lanes="antigravity", env_file=env_path, run=gui_unavail_run, env={"PATH": str(bin_dir), "SSH_TTY": "/dev/ttys001"}, home=home)
            self.assertTrue(fb_res["ok"] and any(c[0] == "agy" and "--print" in c for c in fb_cmds) and not any(c[:2] == ["launchctl", "bootstrap"] for c in fb_cmds))
            # 6. launchctl bootstrap failure attempts bootout and returns error; exit parser handles EX_CONFIG/signals; symlinked or oversized output fails closed.
            bf_cmds: list[list[str]] = []
            def gui_boot_fail(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                bf_cmds.append(list(argv))
                if argv[:2] == ["agy", "--version"]: return subprocess.CompletedProcess(argv, 0, "agy 1.5.30\n", "")  # noqa: E701
                if argv == ["launchctl", "print", gui_domain]: return subprocess.CompletedProcess(argv, 0, "ok\n", "")  # noqa: E701
                if argv[:2] == ["launchctl", "bootstrap"]: return subprocess.CompletedProcess(argv, 5, "", "Bootstrap failed: 5: Input/output error")  # noqa: E701
                if argv[:2] == ["launchctl", "bootout"]: return subprocess.CompletedProcess(argv, 113, "", "not loaded")  # noqa: E701
                raise AssertionError(f"unexpected argv: {argv}")
            with mock.patch.object(worker_service.sys, "platform", "darwin"):
                bf_res = worker_service.run_worker_smoke(lanes="antigravity", env_file=env_path, run=gui_boot_fail, env={"PATH": str(bin_dir), "SSH_CONNECTION": "10.0.0.1 1 10.0.0.2 22"}, home=home)
            self.assertEqual((bf_res["ok"], bf_res["checks"][0]["status"], "Input/output error" in bf_res["checks"][0]["detail"], bf_cmds[-1][:2]), (False, "error", False, ["launchctl", "bootout"]))
            self.assertEqual((worker_service._parse_launchd_exit_code("\tstate = not running\n\tlast exit code = 78: EX_CONFIG\n"), worker_service._parse_launchd_exit_code("\tstate = not running\n\tlast terminating signal = Killed: 9\n"), worker_service._parse_launchd_exit_code("\tstate = running\n\tlast exit code = 0\n")), (78, -9, None))
            (sym_dir := home / "sym-tmp").mkdir(mode=0o700)
            (sym_dir / "smoke.out").symlink_to(env_path)
            self.assertRaises(worker_service.WorkerServiceError, worker_service._read_bounded_regular_text, sym_dir / "smoke.out", name="smoke.out", dir_fd=None)
            (big_f := sym_dir / "big.out").write_bytes(b"x" * (worker_service._MAX_SMOKE_OUTPUT_BYTES + 1))
            self.assertRaisesRegex(worker_service.WorkerServiceError, "exceeds maximum size", worker_service._read_bounded_regular_text, big_f, name="big.out", dir_fd=None)

    def test_service_status_worker_id_pid_fallback_and_skip_readyz(self) -> None:
        self.assertEqual(
            (worker_service._host_labels("MacStudio.local"), worker_service._host_labels("MacStudio.LOCAL."), worker_service._hosts_compatible("MacStudio.local", "macstudio"), worker_service._hosts_compatible("worker1.prod.example.com", "worker1.staging.example.com")),
            (("macstudio",), ("macstudio",), True, False),
        )
        with tempfile.TemporaryDirectory() as tmp:
            h, url = Path(tmp), "https://gate.example.invalid"
            worker_service.run_worker_init(control_plane_url=url, apply=True, skip_smoke=True, no_launchctl=True, home=h)
            pl_path, env_path = h / worker_service.DEFAULT_PLIST_REL, h / ".config/code-mower/worker.env"
            rz_ok = json.dumps({"schema": "code_mower.githubAppHealth.v1", "status": "ok", "version": "3.4.0"}).encode()
            lz_ok = json.dumps({"schema": "code_mower.githubAppHealth.v1", "status": "ok", "owner_action": {"reason": "other_install_rate_limit"}}).encode()
            gui_target = f"{worker_service._launchd_domain()}/{worker_service.LAUNCHAGENT_LABEL}"
            def lc_run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                if "--version" in argv: return subprocess.CompletedProcess(argv, 0, f"code-mower {__version__}\n", "")  # noqa: E701
                if argv == ["launchctl", "print", gui_target]: return subprocess.CompletedProcess(argv, 0, "state = running\npid = 48219\n", "")  # noqa: E701
                if argv == ["scutil", "--get", "LocalHostName"]: return subprocess.CompletedProcess(argv, 0, "MacStudio\n", "")  # noqa: E701
                return subprocess.CompletedProcess(argv, 113, "", "not found")
            # 1. Unpinned plist + macOS gethostname() shift ("Mac") matches registered "MacStudio.local-48219" via verified scutil LocalHostName + PID + lanes (ignoring stale rows).
            ws_shift = json.dumps({"schema": "code_mower.workerStatus.v1", "workers": [{"worker_id": "MacStudio.local-11111", "host": "MacStudio.local", "version": __version__, "stale": True, "status": "stale"}, {"worker_id": "MacStudio.local-48219", "host": "MacStudio.local", "version": __version__, "lanes": list(worker_service.DEFAULT_LANES), "last_seen_at": 200.5, "active_jobs": 0, "stale": False, "status": "online"}], "queue": {}, "policy_count": 1}).encode()
            with mock.patch.object(worker_service.sys, "platform", "darwin"), mock.patch.object(worker_service.socket, "gethostname", return_value="Mac"):
                st_shift = worker_service.run_worker_service_status(check_control_plane=True, control_plane_url=url, run=lc_run, home=h, http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_shift, None))
            self.assertEqual((st_shift["ok"], st_shift["worker_id"], st_shift["registered_worker_id"], st_shift["worker_id_pinned"], st_shift["local_hosts"], st_shift["control_plane"]["worker_status"]["worker_online"], st_shift["control_plane"]["worker_status"]["registered_worker_id"]), (True, "MacStudio.local-48219", "MacStudio.local-48219", False, ["Mac", "MacStudio"], True, "MacStudio.local-48219"))
            # Fail closed without a verified matching OS hostname (even for generic "Mac") or when lanes mismatch.
            cp_no_host = worker_service.verify_control_plane_pairing(url, token="x" * 20, check_auth=True, worker_id="Mac-48219", inferred_pid=48219, local_host="Mac", expected_lanes=list(worker_service.DEFAULT_LANES), http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_shift, None))
            cp_bad_lanes = worker_service.verify_control_plane_pairing(url, token="x" * 20, check_auth=True, worker_id="Mac-48219", inferred_pid=48219, local_host="Mac", local_hosts=["Mac", "MacStudio"], expected_lanes=["codex"], http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_shift, None))
            self.assertEqual((cp_no_host["worker_status"]["worker_online"], cp_bad_lanes["worker_status"]["worker_online"]), (False, False))
            # 2. Multi-host fleet: matches when normalized host matches; fails closed when >1 worker shares PID or host does not match.
            ws_multi_match = json.dumps({"schema": "code_mower.workerStatus.v1", "workers": [{"worker_id": "MacStudio.local-48219", "host": "MacStudio.local", "version": "3.3.0", "stale": False, "status": "online"}, {"worker_id": "linux-ci-1001", "host": "linux-ci", "version": "3.3.0", "stale": False, "status": "online"}], "queue": {}}).encode()
            ws_multi_dup_pid = json.dumps({"schema": "code_mower.workerStatus.v1", "workers": [{"worker_id": "MacStudio.local-48219", "host": "MacStudio.local", "version": "3.3.0", "stale": False, "status": "online"}, {"worker_id": "linux-ci-48219", "host": "linux-ci", "version": "3.3.0", "stale": False, "status": "online"}], "queue": {}}).encode()
            cp_mm = worker_service.verify_control_plane_pairing(url, token="x" * 20, check_auth=True, worker_id="MacStudio-48219", inferred_pid=48219, local_host="MacStudio", http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_multi_match, None))
            cp_m_mismatch = worker_service.verify_control_plane_pairing(url, token="x" * 20, check_auth=True, worker_id="Mac-48219", inferred_pid=48219, local_host="Mac", http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_multi_match, None))
            cp_dup = worker_service.verify_control_plane_pairing(url, token="x" * 20, check_auth=True, worker_id="MacStudio-48219", inferred_pid=48219, local_host="MacStudio", http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_multi_dup_pid, None))
            cp_pinned = worker_service.verify_control_plane_pairing(url, token="x" * 20, check_auth=True, worker_id="Mac-48219", inferred_pid=None, local_host="Mac", http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_shift, None))
            # Unrelated non-generic host and distinct FQDNs with matching shortnames must fail closed even on single-host pairing.
            ws_fqdn = json.dumps({"schema": "code_mower.workerStatus.v1", "workers": [{"worker_id": "worker1.prod.example.com-48219", "host": "worker1.prod.example.com", "version": "3.3.0", "stale": False, "status": "online"}], "queue": {}}).encode()
            cp_unrel = worker_service.verify_control_plane_pairing(url, token="x" * 20, check_auth=True, worker_id="host-a-48219", inferred_pid=48219, local_host="host-a", http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_shift, None))
            cp_fqdn_diff = worker_service.verify_control_plane_pairing(url, token="x" * 20, check_auth=True, worker_id="worker1.staging.example.com-48219", inferred_pid=48219, local_host="worker1.staging.example.com", local_hosts=["worker1.staging.example.com", "worker1"], http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_fqdn, None))
            self.assertEqual((cp_mm["worker_status"]["worker_online"], cp_mm["worker_status"]["registered_worker_id"], cp_m_mismatch["worker_status"]["worker_online"], cp_dup["worker_status"]["worker_online"], cp_pinned["worker_status"]["worker_online"], cp_unrel["worker_status"]["worker_online"], cp_fqdn_diff["worker_status"]["worker_online"]), (True, "MacStudio.local-48219", False, False, False, False, False))
            # 3. --skip-readyz checks /livez + /worker/status without calling /readyz, and fails closed on halted/non-200/malformed /livez or 401 /worker/status.
            seen_urls: list[str] = []
            def skip_rz_http(u: str, _h: dict[str, str], _t: float) -> tuple[int, bytes, str | None]:
                seen_urls.append(u)
                if u.endswith("/readyz"): return 503, b'{"status":"degraded"}', None  # noqa: E701
                return (200, lz_ok, None) if u.endswith("/livez") else (200, ws_shift, None)
            with mock.patch.object(worker_service.sys, "platform", "darwin"), mock.patch.object(worker_service.socket, "gethostname", return_value="Mac"):
                st_skip = worker_service.run_worker_service_status(check_control_plane=True, control_plane_url=url, skip_readyz=True, run=lc_run, home=h, http_get=skip_rz_http)
                st_strict = worker_service.run_worker_service_status(check_control_plane=True, control_plane_url=url, skip_readyz=False, run=lc_run, home=h, http_get=skip_rz_http)
            self.assertEqual((st_skip["ok"], st_skip["control_plane_ok"], st_skip["control_plane"]["readyz"]["status"], st_skip["control_plane"]["livez"]["ok"], st_skip["registered_worker_id"], seen_urls[:2], st_strict["ok"]), (True, True, "skipped", True, "MacStudio.local-48219", [f"{url}/livez", f"{url}/worker/status"], False))
            for bad_lz in ((503, json.dumps({"schema": "code_mower.githubAppHealth.v1", "status": "halted"}).encode()), (200, json.dumps({"schema": "code_mower.githubAppHealth.v1", "status": "halted"}).encode()), (200, b'{"schema":"code_mower.githubAppHealth.v1","status":"halted","status":"ok"}'), (200, b'{"status":"ok"}'), (200, b"not-json")):
                res_bad = worker_service.verify_control_plane_pairing(url, token="x" * 20, check_auth=True, skip_readyz=True, http_get=lambda u, _h, _t, b=bad_lz: (b[0], b[1], None) if u.endswith("/livez") else (_ for _ in ()).throw(AssertionError("must not query /worker/status when /livez unhealthy")))
                self.assertEqual((res_bad["ok"], res_bad["livez"]["ok"], res_bad["worker_status"]["status"]), (False, False, "skipped"))
            res_401 = worker_service.verify_control_plane_pairing(url, token="x" * 20, check_auth=True, skip_readyz=True, http_get=lambda u, _h, _t: (200, lz_ok, None) if u.endswith("/livez") else (401, b"", None))
            self.assertEqual((res_401["ok"], res_401["livez"]["ok"], res_401["worker_status"]["status"]), (False, True, "auth_mismatch"))
            # 4. CLI --skip-readyz and remote SSH forwarding (only sent when check_control_plane and skip_readyz are both True).
            ssh_cmds: list[list[str]] = []
            def fake_ssh(a: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                ssh_cmds.append(list(a))
                return subprocess.CompletedProcess(a, 0, json.dumps({"action": "service.status", "ok": True, "healthy": True, "control_plane_checked": True, "control_plane_ok": True, "control_plane": {"ok": True, "readyz": {"ok": None, "status": "skipped"}, "livez": {"ok": True, "status": "ok"}, "worker_status": {"ok": True, "status": "ok"}}}), "")
            worker_service.run_worker_service_status(host="ops@mac.local", check_control_plane=True, skip_readyz=True, control_plane_url=url, run=fake_ssh)
            worker_service.run_worker_service_status(host="ops@mac.local", check_control_plane=False, skip_readyz=True, run=fake_ssh)
            self.assertRaisesRegex(worker_service.WorkerServiceError, "missing valid control-plane health and auth verification", worker_service.run_worker_service_status, host="ops@mac.local", check_control_plane=True, skip_readyz=False, control_plane_url=url, run=fake_ssh)
            for bad_rem in ({"action": "service.status", "ok": True, "healthy": True, "control_plane_checked": True, "control_plane_ok": True, "control_plane": {"ok": True, "readyz": {"ok": True, "status": "ok"}, "worker_status": None}}, {"action": "service.status", "ok": True, "healthy": True, "control_plane_checked": True, "control_plane_ok": True, "control_plane": {"ok": True, "readyz": {"ok": True, "status": "ok"}, "worker_status": {"ok": False, "status": "auth_mismatch"}}}):
                self.assertRaisesRegex(worker_service.WorkerServiceError, "health and auth verification", worker_service.run_worker_service_status, host="ops@mac.local", check_control_plane=True, control_plane_url=url, run=lambda a, b=bad_rem, **_kw: subprocess.CompletedProcess(a, 0, json.dumps(b), ""))
            self.assertEqual((any("--skip-readyz" in tok for tok in ssh_cmds[0]), any("--skip-readyz" in tok for tok in ssh_cmds[1])), (True, False))
            with mock.patch.object(worker_service, "_default_http_get", side_effect=skip_rz_http), redirect_stdout(out := io.StringIO()):
                rc = cli.main(["worker", "service", "status", "--check-control-plane", "--skip-readyz", "--control-plane-url", url, "--env-file", str(env_path), "--plist-path", str(pl_path), "--no-launchctl", "--json"])
            parsed_cli = json.loads(out.getvalue())
            self.assertEqual((rc, parsed_cli["ok"], parsed_cli["control_plane"]["livez"]["ok"], parsed_cli["control_plane"]["readyz"]["status"]), (0, True, True, "skipped"))

    def test_persisted_worker_state_and_short_hostname_domain_collision_guard(self) -> None:
        # #1585: bare short hostname must never match or override conflicting qualified domains.
        self.assertEqual(
            (worker_service._hosts_compatible("mac", "mac.corp"), worker_service._hosts_compatible("mac.home", "mac"), worker_service._hosts_compatible("mac.corp", "mac.corp"), worker_service._hosts_compatible("MacStudio.local", "macstudio")),
            (False, False, True, True),
        )
        for cand, local_h, hosts, want in (
            ({"worker_id": "mac.corp-48219", "host": "mac", "stale": False, "status": "online"}, "mac.home", ["mac.home", "mac"], None),
            ({"worker_id": "mac.corp-48219", "host": "mac.local", "stale": False, "status": "online"}, "mac.home", ["mac.home", "mac"], None),
            ({"worker_id": "mac-48219", "host": "mac.corp", "stale": False, "status": "online"}, "mac.home", ["mac.home", "mac"], None),
            ({"worker_id": "mac.corp-48219", "host": "mac.home", "stale": False, "status": "online"}, "mac.home", ["mac.home", "mac"], None),
            ({"worker_id": "mac.corp-48219", "host": "mac", "stale": False, "status": "online"}, "mac", ["mac"], None),
            ({"worker_id": "mac-48219", "host": "mac", "stale": False, "status": "online"}, "mac.home", ["mac.home", "mac"], None),
            ({"worker_id": "mac-48219", "host": "mac.corp", "stale": False, "status": "online"}, "mac", ["mac", "mac.home"], None),
            ({"worker_id": "mac.corp-48219", "host": "mac", "stale": False, "status": "online"}, "mac.corp", ["mac.corp", "mac"], "mac.corp-48219"),
            ({"worker_id": "MacStudio.local-48219", "host": "MacStudio.local", "stale": False, "status": "online"}, "Mac.lan", ["Mac.lan", "MacStudio"], "MacStudio.local-48219"),
            ({"worker_id": "MacStudio.corp-48219", "host": "MacStudio.corp", "stale": False, "status": "online"}, "Mac.lan", ["Mac.lan", "MacStudio.corp"], "MacStudio.corp-48219"),
            ({"worker_id": "MacStudio.local-48219", "host": "MacStudio.local", "stale": False, "status": "online"}, "Mac", ["Mac", "MacStudio"], "MacStudio.local-48219"),
        ):
            _, matched_wid, _ = worker_service._match_online_worker([cand], f"{local_h}-48219", inferred_pid=48219, local_host=local_h, local_hosts=hosts)
            self.assertEqual(matched_wid, want, (cand, local_h, hosts))
        # Persisted worker-state.json matches exact running PID even when hostname shifted to generic "Mac" without scutil aliases.
        with tempfile.TemporaryDirectory() as tmp:
            h, url = Path(tmp), "https://gate.example.invalid"
            worker_service.run_worker_init(control_plane_url=url, apply=True, skip_smoke=True, no_launchctl=True, home=h)
            gui_target = f"{worker_service._launchd_domain()}/{worker_service.LAUNCHAGENT_LABEL}"
            rz_ok = json.dumps({"schema": "code_mower.githubAppHealth.v1", "status": "ok"}).encode()
            ws_rows = json.dumps({"schema": "code_mower.workerStatus.v1", "workers": [{"worker_id": "MacStudio.local-48219", "host": "MacStudio.local", "version": __version__, "lanes": list(worker_service.DEFAULT_LANES), "last_seen_at": 300.0, "active_jobs": 0, "stale": False, "status": "online"}], "queue": {}}).encode()
            def lc_no_scutil(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                if "--version" in argv: return subprocess.CompletedProcess(argv, 0, f"code-mower {__version__}\n", "")  # noqa: E701
                if argv == ["launchctl", "print", gui_target]: return subprocess.CompletedProcess(argv, 0, "state = running\npid = 48219\n", "")  # noqa: E701
                return subprocess.CompletedProcess(argv, 113, "", "not found")
            worker.write_worker_state("MacStudio.local-48219", pid=48219, home=h)
            with mock.patch.object(worker_service.sys, "platform", "darwin"), mock.patch.object(worker_service.socket, "gethostname", return_value="Mac"):
                st = worker_service.run_worker_service_status(check_control_plane=True, control_plane_url=url, run=lc_no_scutil, home=h, http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_rows, None))
                # Stale PID in worker-state.json is ignored cleanly (falls back to reconstructed Mac-48219, which does not match without scutil).
                worker.write_worker_state("MacStudio.local-11111", pid=11111, home=h)
                st_stale = worker_service.run_worker_service_status(check_control_plane=True, control_plane_url=url, run=lc_no_scutil, home=h, http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_rows, None))
            cp_state = worker_service.verify_control_plane_pairing(url, token="x" * 20, check_auth=True, worker_id="Mac-48219", inferred_pid=48219, local_host="Mac", worker_state={"pid": 48219, "worker_id": "MacStudio.local-48219"}, http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_rows, None))
            cp_bool_pid = worker_service.verify_control_plane_pairing(url, token="x" * 20, check_auth=True, worker_id="Mac-1", inferred_pid=1, local_host="Mac", worker_state={"pid": True, "worker_id": "MacStudio.local-48219"}, http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_rows, None))
            self.assertEqual((st["ok"], st["worker_id"], st["worker_id_pinned"], st["registered_worker_id"], st["control_plane"]["worker_status"]["worker_online"], st_stale["worker_id"], st_stale["worker_id_pinned"], st_stale["control_plane"]["worker_status"]["worker_online"], cp_state["worker_status"]["worker_online"], cp_state["worker_status"]["registered_worker_id"], cp_bool_pid["worker_status"]["worker_online"]), (True, "MacStudio.local-48219", True, "MacStudio.local-48219", True, worker.default_worker_id(host="Mac", env_file=h / ".config/code-mower/worker.env", home=h), False, False, True, "MacStudio.local-48219", False))
            # Post-restart run_worker_self_update waits briefly for the newly spawned PID to write worker-state.json and ignores unchanged pre-restart state on PID reuse.
            worker.write_worker_state("MacStudio.local-48219", pid=48219, started_at=100.0, home=h)
            clk, polls = [0.0], [0]
            def fake_sleep(dt: float) -> None:
                clk[0] += dt
                polls[0] += 1
                if polls[0] == 2:
                    worker.write_worker_state("MacStudio.corp-51234", pid=51234, started_at=200.0, home=h)
            def post_restart_run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                if "--version" in argv or "code_mower.cli" in argv: return subprocess.CompletedProcess(argv, 0, f"code-mower {__version__}\n", "")  # noqa: E701
                if argv == ["launchctl", "kickstart", "-k", gui_target]: return subprocess.CompletedProcess(argv, 0, "", "")  # noqa: E701
                if argv == ["launchctl", "print", gui_target]: return subprocess.CompletedProcess(argv, 0, "state = running\npid = 51234\n", "")  # noqa: E701
                return subprocess.CompletedProcess(argv, 113, "", "not found")
            with mock.patch.object(worker_service.sys, "platform", "darwin"), mock.patch.object(worker_service.socket, "gethostname", return_value="Mac"), mock.patch.object(worker_service.time, "monotonic", side_effect=lambda: clk[0]), mock.patch.object(worker_service.time, "sleep", side_effect=fake_sleep):
                upd_res = worker_service.run_worker_self_update(version=__version__, apply=True, no_launchctl=False, run=post_restart_run, env={}, home=h, self_update_fn=lambda **_kw: {"ok": True, "status": "updated", "current_version": "3.4.0", "new_version": __version__})
                reused_none = worker_service._read_worker_state_for_pid(h, 51234, wait_seconds=0.0, stale_state={"pid": 51234, "worker_id": "MacStudio.corp-51234", "version": __version__, "started_at": 200.0})
            self.assertEqual((upd_res["ok"], upd_res["service"]["worker_id"], upd_res["service"]["worker_id_pinned"], polls[0], reused_none), (True, "MacStudio.corp-51234", True, 2, None))

    def test_service_status_agrees_with_deterministic_worker_id_across_restarts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h, url = Path(tmp), "https://gate.example.invalid"
            worker_service.run_worker_init(control_plane_url=url, apply=True, skip_smoke=True, no_launchctl=True, home=h)
            env_path = h / ".config/code-mower/worker.env"
            gui_target = f"{worker_service._launchd_domain()}/{worker_service.LAUNCHAGENT_LABEL}"
            expected_wid = worker.default_worker_id(host="MacStudio.local", env_file=env_path, home=h)
            shifted_wid = worker.default_worker_id(host="Mac", env_file=env_path, home=h)
            rz_ok = json.dumps({"schema": "code_mower.githubAppHealth.v1", "status": "ok"}).encode()
            ws_det = json.dumps({"schema": "code_mower.workerStatus.v1", "workers": [{"worker_id": expected_wid, "host": "MacStudio.local", "version": __version__, "lanes": list(worker_service.DEFAULT_LANES), "last_seen_at": 400.0, "active_jobs": 0, "stale": False, "status": "online"}], "queue": {}}).encode()
            pids = iter([48219, 59123])
            def lc_restart(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                if "--version" in argv: return subprocess.CompletedProcess(argv, 0, f"code-mower {__version__}\n", "")  # noqa: E701
                if argv == ["launchctl", "print", gui_target]: return subprocess.CompletedProcess(argv, 0, f"state = running\npid = {next(pids)}\n", "")  # noqa: E701
                if argv == ["scutil", "--get", "LocalHostName"]: return subprocess.CompletedProcess(argv, 0, "MacStudio\n", "")  # noqa: E701
                return subprocess.CompletedProcess(argv, 113, "", "not found")
            with mock.patch.object(worker_service.sys, "platform", "darwin"), mock.patch.object(worker_service.socket, "gethostname", return_value="MacStudio.local"):
                st1 = worker_service.run_worker_service_status(check_control_plane=True, control_plane_url=url, run=lc_restart, home=h, http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_det, None))
                worker.write_worker_state(expected_wid, pid=59123, home=h)
                st2 = worker_service.run_worker_service_status(check_control_plane=True, control_plane_url=url, run=lc_restart, home=h, http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_det, None))
            self.assertEqual((st1["worker_id"], st1["control_plane"]["worker_status"]["worker_online"], st2["worker_id"], st2["worker_id_pinned"], st2["control_plane"]["worker_status"]["worker_online"]), (expected_wid, True, expected_wid, True, True))
            # _read_worker_state_for_pid accepts deterministic all-digit 8-hex suffix for matching install, while rejecting mismatched PID or foreign install suffix.
            worker.write_worker_state("MacStudio.local-12345678", pid=59123, home=h)
            self.assertEqual(worker_service._read_worker_state_for_pid(h, 59123, expected_install_suffix="12345678")["worker_id"], "MacStudio.local-12345678")
            self.assertIsNone(worker_service._read_worker_state_for_pid(h, 59123, expected_install_suffix="deadbeef"))
            worker.write_worker_state("MacStudio.local-48219", pid=59123, home=h)
            self.assertIsNone(worker_service._read_worker_state_for_pid(h, 59123, expected_install_suffix="12345678"))
            # Bonjour hostname shift ("Mac") matches deterministic suffix even when another unrelated host shares the exact same install hash; conflicting FQDN still fails closed.
            ws_shared_hash = json.dumps({"schema": "code_mower.workerStatus.v1", "workers": [{"worker_id": expected_wid, "host": "MacStudio.local", "version": __version__, "lanes": list(worker_service.DEFAULT_LANES), "last_seen_at": 400.0, "active_jobs": 0, "stale": False, "status": "online"}, {"worker_id": f"MacMini.local-{expected_wid.rsplit('-', 1)[1]}", "host": "MacMini.local", "version": __version__, "lanes": list(worker_service.DEFAULT_LANES), "last_seen_at": 400.0, "active_jobs": 0, "stale": False, "status": "online"}], "queue": {}}).encode()
            cp_shift = worker_service.verify_control_plane_pairing(url, token="x" * 20, check_auth=True, worker_id=shifted_wid, inferred_pid=48219, local_host="Mac", local_hosts=["Mac", "MacStudio"], expected_lanes=list(worker_service.DEFAULT_LANES), http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_shared_hash, None))
            cp_bad = worker_service.verify_control_plane_pairing(url, token="x" * 20, check_auth=True, worker_id=shifted_wid, inferred_pid=48219, local_host="Mac.corp", local_hosts=["Mac.corp", "Mac"], expected_lanes=list(worker_service.DEFAULT_LANES), http_get=lambda u, _h, _t: (200, rz_ok if u.endswith("/readyz") else ws_shared_hash, None))
            self.assertEqual((cp_shift["worker_status"]["worker_online"], cp_shift["worker_status"]["registered_worker_id"], cp_bad["worker_status"]["worker_online"]), (True, expected_wid, False))
            # Explicit --worker-id in plist is preserved over the deterministic default.
            pl_path = h / worker_service.DEFAULT_PLIST_REL
            pl = plistlib.loads(pl_path.read_bytes())
            pl["ProgramArguments"] = [*pl["ProgramArguments"], "--worker-id", "custom-pinned-01"]
            pl_path.write_bytes(plistlib.dumps(pl))
            st_pin = worker_service.run_worker_service_status(no_launchctl=True, home=h)
            self.assertEqual((st_pin["worker_id"], st_pin["worker_id_pinned"]), ("custom-pinned-01", True))
if __name__ == "__main__": unittest.main()  # noqa: E701
