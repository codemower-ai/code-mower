"""Offline unit tests for `code-mower worker` lifecycle CLI, LaunchAgent, smoke, and self-update."""
from __future__ import annotations
import io, json, os, plistlib, stat, subprocess, sys, tempfile, unittest  # noqa: E401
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
if __name__ == "__main__": unittest.main()  # noqa: E701
