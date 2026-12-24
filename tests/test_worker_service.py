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
            self.assertTrue(rem["ok"] and seen_timeouts and seen_timeouts[0] >= worker_service.runners.SSH_TIMEOUT + len(worker.LANE_MODULES) * 60.0 + 30.0)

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
            self.assertEqual((hp, cp_bad["ok"], cp_bad["control_plane_checked"], cp_bad["control_plane_ok"], "invalid control-plane URL" in cp_bad["control_plane_error"], "Control plane: failed" in worker_service.render_worker_text(cp_bad), rc_emit, cp_wrong["ok"], cp_plain["control_plane_url"], cp_plain["healthy"], cp_plain["control_plane_auth_ready"], cp_plain["control_plane_url_conflict"], cp_conf["ok"], cp_cgonly["ok"], cp_cgonly["control_plane_auth_ready"], cp_nourl["ok"], cp_nourl["control_plane_auth_ready"], cp_rem["ok"], cp_rem["control_plane_ok"], cp_rem["control_plane_error"], cp_rem_to[0] >= worker_service.runners.SSH_TIMEOUT + 2 * worker.DEFAULT_HTTP_TIMEOUT_SECONDS + 10.0, cp_nostale["worker_status"]["worker_online"], cp_nostale["worker_status"]["online_workers"]), ([], False, True, False, True, True, 1, False, "https://other.example.invalid", True, False, True, False, False, False, False, False, False, False, "auth mismatch", True, False, 0))

    def test_drain_guards_explicit_repair_verify_release_and_readonly_locks(self) -> None:
        cp = lambda a, rc=0, out="", err="": subprocess.CompletedProcess(a, rc, out, err)  # noqa: E731
        with tempfile.TemporaryDirectory() as tmp:
            h, vp = Path(tmp), Path(tmp) / "venv"
            (vp / "bin").mkdir(parents=True)
            (vp / "pyvenv.cfg").write_text("", encoding="utf-8")
            py, pl, ev = vp / "bin/python", h / "worker.plist", h / "worker.env"
            py.write_text("", encoding="utf-8")
            ev.write_text("CODE_MOWER_WORKER_TOKEN=cmw-drain-test-tok\nCODE_MOWER_CONTROL_PLANE_URL=https://gate.example.com\n", encoding="utf-8")
            os.chmod(ev, 0o600)
            pl.write_bytes(plistlib.dumps({"Label": worker_service.LAUNCHAGENT_LABEL, "ProgramArguments": [str(py), "-m", "code_mower.worker", "--control-plane-url", "https://gate.example.com", "--env-file", str(ev)]}))
            # 1) Explicit --version without --no-downgrade repairs a corrupt worker package using --force-reinstall.
            installed, repair_cmds = [False], []
            def repair_run(a: list[str], **_k: object) -> subprocess.CompletedProcess[str]:
                if "install" in a:
                    installed[0] = True
                    repair_cmds.append(list(a))
                    return cp(a, 0)
                if "--version" in a and "pip" in a:
                    return cp(a, 0, "pip 24.0\n")
                if "--version" in a:
                    return cp(a, 0, "code-mower 3.1.0\n") if installed[0] else cp(a, 1, err="ImportError: corrupt")
                return cp(a, 0)
            rep = worker_service.run_worker_self_update(version="3.1.0", apply=True, no_launchctl=True, plist_path=pl, home=h, run=repair_run, env={})
            self.assertTrue(rep["ok"] and installed[0] and "--force-reinstall" in repair_cmds[0] and rep["after_version"] == "3.1.0")
            # 2) --verify-release fails closed during dry-run even when the requested version is already installed.
            with mock.patch.object(self_update, "fetch_pypi_version", side_effect=self_update.SelfUpdateError("version 3.1.0 yanked")):
                self.assertRaisesRegex(worker_service.WorkerServiceError, "3.1.0 yanked", worker_service.run_worker_self_update, version="3.1.0", no_downgrade=True, verify_release=True, apply=False, no_launchctl=True, plist_path=pl, home=h, run=lambda a, **_k: cp(a, 0, "code-mower 3.1.0\n") if "code_mower.cli" in a else cp(a, 0), env={})
            # 3) Retained ahead-of-latest worker checks Cloud Gate /readyz against the retained version (3.2.0).
            rz_310 = lambda u, _h, _t: (200, json.dumps({"schema": worker_service._CLOUD_GATE_HEALTH_SCHEMA, "status": "ok", "version": "3.1.0"}).encode(), None)  # noqa: E731
            with mock.patch.object(self_update, "fetch_pypi_version", return_value="3.1.0"):
                self.assertRaisesRegex(worker_service.WorkerServiceError, "3.1.0 != 3.2.0", worker_service.run_worker_self_update, version=None, check_gate_version=True, control_plane_url="https://gate.example.com", apply=True, no_launchctl=True, plist_path=pl, home=h, run=lambda a, **_k: cp(a, 0, "code-mower 3.2.0\n") if "code_mower.cli" in a else cp(a, 0), http_get=rz_310, env={})
            # 4) --no-downgrade refuses downgrade and --require-drain-owner refuses lost drain.
            self.assertRaisesRegex(worker_service.WorkerServiceError, "refusing worker downgrade", worker_service.run_worker_self_update, version="3.0.0", no_downgrade=True, apply=True, no_launchctl=True, plist_path=pl, home=h, run=lambda a, **_k: cp(a, 0, "code-mower 3.1.0\n") if "--version" in a else cp(a, 0), env={})
            lost_http = lambda _u, _h, _t: (200, json.dumps({"schema": worker_service._WORKER_STATUS_SCHEMA, "draining": False, "global_draining": False, "draining_workers": [], "in_flight_jobs": 0, "workers": []}).encode(), None)  # noqa: E731
            self.assertRaisesRegex(worker_service.WorkerServiceError, "global drain ownership lost", worker_service.run_worker_self_update, version="3.1.0", require_drain_owner="owner-1", control_plane_url="https://gate.example.com", apply=True, no_launchctl=True, plist_path=pl, home=h, run=lambda a, **_k: cp(a, 0, "code-mower 3.0.0\n") if "code_mower.cli" in a else (cp(a, 0, "/p/cm.py\n") if "-c" in a else cp(a, 0)), http_get=lost_http, env={})
            # 5) Local worker LaunchAgent conflict detection catches Program overrides and shared runner venvs.
            lpl, rv_p = h / "Library/LaunchAgents/com.custom.worker.plist", h / "rv"
            lpl.parent.mkdir(parents=True, exist_ok=True)
            (rv_p / "bin").mkdir(parents=True)
            (rv_p / "pyvenv.cfg").write_text("", encoding="utf-8")
            (rv_p / "bin/python").write_text("", encoding="utf-8")
            os.chmod(rv_p / "bin/python", 0o755)
            lpl.write_bytes(plistlib.dumps({"Label": "com.custom.worker", "Program": str(rv_p / "bin/python"), "ProgramArguments": [str(py), "-m", "code_mower.worker"]}))
            self.assertIsNotNone(worker_service._check_local_worker_conflict({"HOME": str(h), "CODE_MOWER_RUNNER_VENV": str(rv_p)}, check_launchd=False, run=lambda *_a, **_k: self.fail("no exec")))
            self.assertIsNone(worker_service._check_local_worker_conflict({"HOME": str(h), "CODE_MOWER_RUNNER_VENV": str(rv_p)}, check_launchd=False, check_runner_venv=False, run=lambda *_a, **_k: self.fail("no exec")))
            self.assertRaisesRegex(self_update.SelfUpdateError, "local worker LaunchAgent shares", worker_service._verify_self_update_drain, None, None, None, check_local_worker=True, env={"HOME": str(h), "CODE_MOWER_RUNNER_VENV": str(rv_p)})
            for alt_prog in ([str(rv_p / "bin/code-mower"), "worker", "run"], [str(rv_p / "bin/python"), "-u", "-m", "code_mower.worker"], ["/bin/sh", "-c", "code-mower worker run"]):
                lpl.write_bytes(plistlib.dumps({"Label": "com.custom.worker", "ProgramArguments": alt_prog}))
                self.assertIsNotNone(worker_service._check_local_worker_conflict({"HOME": str(h), "CODE_MOWER_RUNNER_VENV": str(rv_p)}, check_launchd=False, run=lambda *_a, **_k: self.fail("no exec")))
            # 6) _non_venv_lock_cm uses user fallback only when purelib is non-writable, and fails closed when writable lock is denied.
            shared_pl = h / "shared_purelib"
            shared_pl.mkdir()
            with mock.patch.object(os, "access", return_value=False), self_update._non_venv_lock_cm(str(shared_pl), lk_home=h, user_fallback_key="ro-key"):
                ro_exists = (h / ".local/state/code-mower" / f"self-update-{__import__('hashlib').sha256(b'ro-key').hexdigest()[:16]}.lock").is_file()
            with mock.patch.object(worker_service.runners, "_venv_upgrade_lock", side_effect=PermissionError(13, "denied")), self.assertRaises(PermissionError):
                with self_update._non_venv_lock_cm(str(shared_pl), lk_home=h, user_fallback_key="ro-key"):
                    pass
            self.assertTrue(ro_exists)
            # 7) _verify_self_update_drain, chained --sync-rules, and user-site fallback conflict checks fail closed.
            self.assertRaisesRegex(self_update.SelfUpdateError, "invalid --require-drain-owner", worker_service._verify_self_update_drain, "https://gate.example.com", "tok-123", "   ")
            self.assertRaisesRegex(self_update.SelfUpdateError, "invalid --require-drain-owner", self_update.run_self_update, version="3.1.0", dry_run=True, require_drain_owner="", install_info=self_update.InstallInfo("pip", str(py), "pip"), env={})
            bad_rz = lambda u, _h, _t: (200, json.dumps({"schema": worker_service._CLOUD_GATE_HEALTH_SCHEMA, "status": "ok", "version": "3.0.0"}).encode(), None)  # noqa: E731
            self.assertRaisesRegex(self_update.SelfUpdateError, "Cloud Gate /readyz", worker_service._verify_self_update_drain, "https://gate.example.com", None, None, target_version="3.1.0", check_gate_version=True, http_get=bad_rz)
            self.assertRaisesRegex(self_update.SelfUpdateError, "global drain ownership lost", worker_service._verify_self_update_drain, "https://gate.example.com", "tok-123", "owner-1", http_get=lost_http)
            with mock.patch.object(worker_service, "_default_http_get", side_effect=lost_http), mock.patch.object(self_update, "fetch_pypi_version", return_value="3.1.0"):
                sr_fail = self_update.run_self_update(current_version="3.1.0", sync_rules=True, require_drain_owner="owner-1", control_plane_url="https://gate.example.com", drain_token="tok-123", install_info=self_update.InstallInfo("pip", str(py), "pip"), home=h, run=lambda a, **_k: cp(a, 0, "code-mower 3.1.0\n"), env={})
            self.assertTrue(not sr_fail["ok"] and sr_fail["new_version"] == "3.1.0" and "global drain ownership lost" in sr_fail["sync_rules"]["error"])
            # Revalidates drain after acquiring rule-sync lock before writing rule files, preserving upgrade report.
            (h / ".codex").mkdir(exist_ok=True)
            sr_calls = [0]
            def _sr_drain_drop(_u: str, _h: dict[str, str], _t: float) -> tuple[int, bytes, str | None]:
                sr_calls[0] += 1
                ok_d = sr_calls[0] == 1
                return 200, json.dumps({"schema": worker_service._WORKER_STATUS_SCHEMA, "draining": ok_d, "global_draining": ok_d, "draining_workers": ([{"worker_id": "*", "requested_by": "owner-1"}] if ok_d else []), "in_flight_jobs": 0, "workers": []}).encode(), None
            with mock.patch.object(worker_service, "_default_http_get", side_effect=_sr_drain_drop), mock.patch.object(self_update, "fetch_pypi_version", return_value="3.1.0"):
                sr_drop = self_update.run_self_update(current_version="3.1.0", sync_rules=True, require_drain_owner="owner-1", control_plane_url="https://gate.example.com", drain_token="tok-123", install_info=self_update.InstallInfo("pip", str(py), "pip"), home=h, run=lambda a, **_k: cp(a, 0, "code-mower 3.1.0\n"), env={})
            self.assertTrue(not sr_drop["ok"] and "global drain ownership lost" in sr_drop["sync_rules"]["error"] and not (h / ".codex/AGENTS.md").exists())
            # Rejects LaunchAgent env drift in `environment`, `default environment`, or `inherited environment`.
            for env_blk in ("default environment = {\n\tPATH => /usr/bin\n}\nenvironment = {\n\tPYTHONPATH => /tmp/stale\n}", "default environment = {\n\tPYTHONPATH => /tmp/def\n}", "inherited environment = {\n\tPYTHONPATH => /tmp/inh\n}"):
                lc_d = f"state = running\npid = 42\narguments = {{\n\t{py}\n\t-m\n\tcode_mower.worker\n\t--control-plane-url\n\thttps://gate.example.com\n\t--env-file\n\t{ev}\n}}\n{env_blk}\n"
                with mock.patch.object(worker_service.sys, "platform", "darwin"):
                    self.assertRaisesRegex(worker_service.WorkerServiceError, "arguments, environment, or identity drifted", worker_service.run_worker_self_update, version="3.1.0", require_drain_owner="owner-1", control_plane_url="https://gate.example.com", apply=True, plist_path=pl, home=h, run=lambda a, _lc=lc_d, **_k: cp(a, 0 if a[-1].startswith("gui/") else 113, _lc if a[-1].startswith("gui/") else "") if a[0] == "launchctl" else (cp(a, 0, "code-mower 3.0.0\n") if "code_mower.cli" in a else (cp(a, 0, "/p/cm.py\n") if "-c" in a else cp(a, 0))), http_get=lost_http, env={})
            # Orphaned non-venv dist-info with missing module triggers --force-reinstall on both dry-run and apply.
            (shared_pl / "code_mower-3.1.0.dist-info").mkdir()
            nv_py, nv_pl, nv_cmds = h / "sysbin/python3", h / "nv.plist", []
            nv_py.parent.mkdir(exist_ok=True); nv_py.write_text("", encoding="utf-8")  # noqa: E702
            nv_pl.write_bytes(plistlib.dumps({"Label": worker_service.LAUNCHAGENT_LABEL, "ProgramArguments": [str(nv_py), "-m", "code_mower.worker", "--control-plane-url", "https://gate.example.com", "--env-file", str(ev)]}))
            def _nv_run(a: list[str], **_k: object) -> subprocess.CompletedProcess[str]:
                if "install" in a: nv_cmds.append(list(a)); return cp(a, 0)  # noqa: E701, E702
                if "sysconfig" in " ".join(a): return cp(a, 0, f"{shared_pl}\n")  # noqa: E701
                if "--version" in a and "pip" in a: return cp(a, 0, "pip 24.0\n")  # noqa: E701
                return cp(a, 0, "code-mower 3.1.0\n") if ("--version" in a and nv_cmds) else (cp(a, 1, err="No module named 'code_mower'") if "--version" in a else cp(a, 0))
            dry_nv = worker_service.run_worker_self_update(version="3.1.0", apply=False, no_launchctl=True, plist_path=nv_pl, home=h, run=_nv_run, env={})
            self.assertTrue("--force-reinstall" in (dry_nv["update"]["command"] or ()) and worker_service.run_worker_self_update(version="3.1.0", apply=True, no_launchctl=True, plist_path=nv_pl, home=h, run=_nv_run, env={})["ok"] and "--force-reinstall" in nv_cmds[0])
            # Plist-only control-plane URL works, and post-restart failure on already_ok still reports mutated=True.
            ev.write_text("CODE_MOWER_WORKER_TOKEN=cmw-drain-test-tok\n", encoding="utf-8")
            os.chmod(ev, 0o600)
            ok_dr = lambda u, _h, _t: (200, json.dumps({"schema": worker_service._WORKER_STATUS_SCHEMA, "draining": True, "global_draining": True, "draining_workers": [{"worker_id": "*", "requested_by": "owner-1"}], "in_flight_jobs": 0, "workers": []}).encode(), None)  # noqa: E731
            with mock.patch.object(worker_service, "run_worker_service_restart", side_effect=worker_service.WorkerServiceError("restart failed")):
                rst_fail = worker_service.run_worker_self_update(version="3.1.0", no_downgrade=True, require_drain_owner="owner-1", control_plane_url="https://gate.example.com", apply=True, no_launchctl=True, plist_path=pl, home=h, run=lambda a, **_k: cp(a, 0, "code-mower 3.1.0\n") if "code_mower.cli" in a else cp(a, 0), http_get=ok_dr, env={})
            self.assertEqual((rst_fail["ok"], rst_fail["status"], rst_fail.get("mutated")), (False, "post_install_failed", True))
            ro_us = h / "ro_user_site"
            with mock.patch.object(worker_service.sys, "executable", str(h / "sys_py")), mock.patch.object(self_update, "_non_venv_lock_key", return_value=str(shared_pl)), mock.patch.object(self_update.site, "ENABLE_USER_SITE", True), mock.patch.object(self_update.site, "getusersitepackages", return_value=str(ro_us)), mock.patch.object(os, "access", return_value=False):
                self.assertTrue(worker_service._shares_local_install("/usr/local/bin/python3", env={"HOME": str(h)}, base_home=h, probe_python=True, run=lambda a, **_k: cp(a, 0, f"{os.path.realpath(str(ro_us))}\n"))[0])
if __name__ == "__main__": unittest.main()  # noqa: E701
