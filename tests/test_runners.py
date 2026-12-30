"""Focused offline unit tests for `code-mower runners` (#1223)."""

from __future__ import annotations

import io
import json
import os
import plistlib
import shlex
import stat
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from code_mower import cli, doctor, fleet_exec, runners


def _make_venv(root: Path, rel: str = ".local/share/code-mower/audit-runner-venv") -> Path:
    venv = root / rel
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    for name in ("python", "pip"):
        p = venv / "bin" / name
        p.write_text("", encoding="utf-8")
        os.chmod(p, 0o755)
    return venv


class RunnersTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_sys = TemporaryDirectory()
        self.addCleanup(self._tmp_sys.cleanup)
        env_p = mock.patch.dict(os.environ, {"HOME": self._tmp_sys.name}, clear=False)
        env_p.start()
        self.addCleanup(env_p.stop)
        for key in ("CODE_MOWER_RUNNER_VENV", "CODEX_AUDIT_VENV_PATH", "CODE_MOWER_PYTHON"):
            os.environ.pop(key, None)
        p = mock.patch.object(runners, "SYSTEM_SYSTEMD_DIR", Path(self._tmp_sys.name) / "etc-systemd")
        p.start()
        self.addCleanup(p.stop)

    def test_validators_and_ssh_shell_false(self) -> None:
        self.assertEqual((runners.validate_host("audit-mac.local"), runners.validate_host("ops@runner-01.example"), runners.validate_repo("owner/repo-1"), runners.validate_runner_name("mac-audit-01"), runners.validate_labels("self-hosted, macOS, self-hosted"), runners.validate_target("latest"), runners.validate_target("1.9.0")), ("audit-mac.local", "ops@runner-01.example", "owner/repo-1", "mac-audit-01", ["self-hosted", "macOS"], None, "1.9.0"))
        for fn, bads in ((runners.validate_host, ("-oProxyCommand=id", "host;rm", "a b", "bad..host", "u@a@b", "", "host\nid")), (runners.validate_repo, ("owner", "owner/..", "../repo", "owner/repo/extra", "owner/repo;id")), (runners.validate_runner_name, ("-bad", "../escape", "has space", "a;b", "")), (runners.validate_labels, ("self-hosted,bad;label", "")), (runners.validate_env_var, ("123BAD", "FOO;id", "BAD-VAR", "")), (runners.validate_target, ("--index-url=https://evil.example",))):
            for bad in bads:
                self.assertRaises(runners.RunnerError, fn, bad)
        seen: list[tuple[list[str], bool, float | None]] = []
        fake_ssh = lambda argv, shell=True, timeout=None, **_kw: (seen.append((list(argv), shell, timeout)), subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True, "action": "status", "runner_count": 1}), ""))[1]  # noqa: E731
        rep, up = runners.run_runners_status(host="ops@mac-mini.local", runners_dir="~/runners", run=fake_ssh), runners.upgrade_runner_venv(host="ops@mac-mini.local", target="1.9.0", dry_run=True, run=fake_ssh)
        add_ssh = runners.run_runners_add(repo="owner/demo", name="mac-demo", host="ops@mac-mini.local", dry_run=True, run=fake_ssh)
        self.assertEqual((rep["host"], up["host"], add_ssh["host"], seen[0][1], seen[0][0][:7]), ("ops@mac-mini.local", "ops@mac-mini.local", "ops@mac-mini.local", False, ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", "ops@mac-mini.local"]))
        self.assertEqual((seen[0][2], seen[1][2], seen[2][2]), (runners.REMOTE_STATUS_SSH_TIMEOUT, runners.REMOTE_UPGRADE_SSH_TIMEOUT, runners.REMOTE_UPGRADE_SSH_TIMEOUT))
        self.assertGreaterEqual(runners.REMOTE_STATUS_SSH_TIMEOUT, 120.0)
        self.assertGreater(runners.REMOTE_STATUS_SSH_TIMEOUT, runners.MAX_LOCAL_STATUS_SECONDS)
        self.assertGreater(runners.REMOTE_UPGRADE_SSH_TIMEOUT, runners.MAX_LOCAL_UPGRADE_SECONDS)
        self.assertGreater(runners.REMOTE_UPGRADE_SSH_TIMEOUT, runners.UPGRADE_TIMEOUT)
        self.assertTrue("code-mower runners status --json" in seen[0][0][7] and "code-mower runners upgrade --target 1.9.0 --json --dry-run" in seen[1][0][7])
        # Structured remote JSON errors (exit 1 + JSON on stdout) are preserved rather than masked as SSH transport errors
        remote_err = runners.run_runners_add(repo="owner/demo", name="mac-demo", host="ops@mac-mini.local", run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 1, json.dumps({"schema_version": runners.SCHEMA_VERSION, "action": "add", "ok": False, "status": "error", "error": "RUNNER_BINARIES_MISSING: config.sh missing"}), ""))
        self.assertEqual((remote_err["ok"], remote_err["status"], remote_err["host"], "RUNNER_BINARIES_MISSING" in remote_err["error"]), (False, "error", "ops@mac-mini.local", True))
        self.assertIn("RUNNER_BINARIES_MISSING", runners.render_runners_text(remote_err))
        # Remote `runners add --host mac-studio --dry-run` explicitly identifies the remote host on follow-up commands, forwards --enabled-var, and omits --labels when unset so the remote host derives its own platform/arch defaults
        with TemporaryDirectory() as rem_tmp, mock.patch.object(runners.sys, "platform", "darwin"), mock.patch.object(runners.platform, "machine", return_value="arm64"):
            local_plan = runners.run_runners_add(repo="owner/demo", name="mac-demo", enabled_var="CUSTOM_AUDIT_RUNNER_ENABLED", dry_run=True, home=Path(rem_tmp), env={"HOME": rem_tmp})
        rem_ssh_cmds: list[list[str]] = []
        remote_add = runners.run_runners_add(repo="owner/demo", name="mac-demo", enabled_var="CUSTOM_AUDIT_RUNNER_ENABLED", host="mac-studio", dry_run=True, run=lambda argv, **_kw: (rem_ssh_cmds.append(list(argv)), subprocess.CompletedProcess(argv, 0, json.dumps(local_plan), ""))[1])
        self.assertEqual((remote_add["host"], remote_add["enabled_var"], "--enabled-var CUSTOM_AUDIT_RUNNER_ENABLED" in rem_ssh_cmds[0][7], "--labels" in rem_ssh_cmds[0][7]), ("mac-studio", "CUSTOM_AUDIT_RUNNER_ENABLED", True, False))
        # Explicit --labels IS forwarded over SSH when provided by caller
        runners.run_runners_add(repo="owner/demo", name="mac-demo", labels="self-hosted,custom", host="mac-studio", dry_run=True, run=lambda argv, **_kw: (rem_ssh_cmds.append(list(argv)), subprocess.CompletedProcess(argv, 0, json.dumps(local_plan), ""))[1])
        self.assertIn("--labels self-hosted,custom", rem_ssh_cmds[1][7])
        self.assertTrue(all(s.startswith("On mac-studio: ") for s in (*remote_add["manual_follow_up"][:3], remote_add["manual_follow_up"][4])))
        self.assertTrue(remote_add["manual_follow_up"][3].startswith("Repo config: Ensure owner_surface.local_audit_runner_labels "))
        self.assertTrue(remote_add["manual_follow_up"][5].startswith("Local (or any host with gh auth): gh variable set CUSTOM_AUDIT_RUNNER_ENABLED "))
        rem_text = runners.render_runners_text(remote_add)
        self.assertTrue("Next manual steps (remote host: mac-studio):" in rem_text and "On mac-studio: cd " in rem_text)
        # Default runner labels derive dynamically from target host OS + arch
        for plat, mach, exp_lbl in (("darwin", "arm64", "self-hosted,macOS,ARM64,code-mower-audit"), ("darwin", "x86_64", "self-hosted,macOS,X64,code-mower-audit"), ("linux", "x86_64", "self-hosted,Linux,X64,code-mower-audit"), ("linux", "aarch64", "self-hosted,Linux,ARM64,code-mower-audit")):
            with mock.patch.object(runners.sys, "platform", plat), mock.patch.object(runners.platform, "machine", return_value=mach):
                self.assertEqual(runners.default_runner_labels(), exp_lbl)

    def test_status_discovers_launchd_systemd_dirs_drift_and_redacts_secrets(self) -> None:
        with TemporaryDirectory() as tmp:
            home, venv = Path(tmp), _make_venv(Path(tmp))
            r1, r2 = home / "code-mower-audit-runners/repo-alpha", home / "code-mower-audit-runners/repo-beta"
            for d in (r1, r2, home / "Library/LaunchAgents", home / ".config/systemd/user"):
                d.mkdir(parents=True)
            (r1 / ".runner").write_text(json.dumps({"agentName": "alpha-runner", "gitHubUrl": "https://github.com/owner/repo-alpha"}), encoding="utf-8-sig")
            (r2 / ".runner").write_text(json.dumps({"agentName": "beta-runner", "gitHubUrl": "https://github.com/owner/repo-beta"}), encoding="utf-8")
            (r1 / ".env").write_text(f"USER=runner\nLOGNAME=runner\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={venv / 'bin/python'}\nCODEX_AUDIT_VENV_PATH={home / 'project-review-venv'}\nRUNNER_LABELS=self-hosted,macOS,code-mower-audit\nEXTRA_KEY=fixture-secret-val\n", encoding="utf-8")
            (home / "Library/LaunchAgents/actions.runner.owner-alpha.plist").write_bytes(plistlib.dumps({"Label": "actions.runner.owner-alpha", "WorkingDirectory": str(r1), "SessionCreate": True}))
            # Corrupted/partial XML LaunchAgent plist must be ignored without crashing status or self-update discovery
            (home / "Library/LaunchAgents/actions.runner.corrupted.plist").write_text("<plist><dict><key>Broken", encoding="utf-8")
            (home / ".config/systemd/user/actions.runner.owner-beta.service").write_text(f"[Service]\nWorkingDirectory={r2}\n", encoding="utf-8")
            # System-level /etc/systemd/system symlinked unit (with quoted WorkingDirectory containing spaces and optional '-' prefix) plus broken symlink ignored cleanly
            r3 = home / "opt runners/repo gamma"
            r3.mkdir(parents=True)
            (r3 / ".runner").write_text(json.dumps({"agentName": "gamma-runner", "gitHubUrl": "https://github.com/owner/repo-gamma"}), encoding="utf-8")
            (r3 / ".env").write_text(f"USER=runner\nLOGNAME=runner\nSHELL=/bin/bash\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={venv / 'bin/python'}\n", encoding="utf-8")
            sys_sd = Path(self._tmp_sys.name) / "etc-systemd"
            sys_sd.mkdir(parents=True)
            unit_target = home / "unit-store/actions.runner.owner-gamma.service"
            unit_target.parent.mkdir(parents=True)
            cur_user = runners._current_username() or "runner"
            unit_target.write_text(f'[Service]\nUser={cur_user}\nWorkingDirectory=-"{r3}"\n', encoding="utf-8")
            (sys_sd / "actions.runner.owner-gamma.service").symlink_to(unit_target)
            (sys_sd / "actions.runner.broken-link.service").symlink_to(home / "unit-store/missing.service")
            calls: list[tuple[list[str], bool]] = []
            rep = runners.run_runners_status(home=home, current_version="1.8.0", env={"HOME": str(home)}, run=lambda argv, shell=True, **_kw: (calls.append((list(argv), shell)), subprocess.CompletedProcess(argv, 0, "code-mower 1.7.0\n", ""))[1])
            by_name = {r["name"]: r for r in rep["runners"]}
            self.assertEqual((rep["ok"], rep["healthy"], rep["version_drift"], rep["venv_version"], rep["runner_count"], len(rep["session_create_plists"]), calls[0][1]), (True, False, True, "1.7.0", 3, 1, False))
            self.assertEqual((by_name["alpha-runner"]["service_type"], by_name["alpha-runner"]["session_create"], by_name["alpha-runner"]["repo"], by_name["beta-runner"]["service_type"], by_name["gamma-runner"]["service_type"], by_name["gamma-runner"]["venv_path"]), ("launchd", True, "owner/repo-alpha", "systemd", "systemd", os.path.abspath(str(venv))))
            self.assertEqual(runners.detect_local_runner_venv(home=home, env={"HOME": str(home)}), Path(os.path.abspath(str(venv))))
            self.assertNotIn("fixture-secret-val", json.dumps(rep) + runners.render_runners_text(rep))
            self.assertIn("SessionCreate=true", runners.render_runners_text(rep))
            self.assertTrue(any("actions.runner.corrupted.plist" in i and "malformed LaunchAgent plist" in i for i in rep["issues"]))
            self.assertTrue(any("beta-runner" in i and "missing required service variables" in i for i in rep["issues"]))
            # Even with matching venv and no SessionCreate, missing_required_env marks status unhealthy; malformed gitHubUrl does not crash
            only_env = home / "env-check-runners/r-missing-lang"
            only_env.mkdir(parents=True)
            (only_env / ".runner").write_text(json.dumps({"agentName": "lang-miss", "gitHubUrl": "https://[invalid-ipv6"}), encoding="utf-8")
            (only_env / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nCODE_MOWER_PYTHON={venv / 'bin/python'}\n", encoding="utf-8")
            env_rep = runners.run_runners_status(home=home / "clean-home", runners_dir=home / "env-check-runners", current_version="1.8.0", env={"HOME": str(home / "clean-home")}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", ""))
            lang_r = next(r for r in env_rep["runners"] if r["name"] == "lang-miss")
            self.assertEqual((env_rep["ok"], env_rep["healthy"], lang_r["repo"], any("LANG" in i for i in env_rep["issues"])), (True, False, None, True))
            # Configured runner with all 4 service env vars and matching default venv, but missing CODE_MOWER_PYTHON, is unhealthy
            no_py_home = home / "no-py-home"
            _make_venv(no_py_home)
            no_py_dir = no_py_home / "code-mower-audit-runners/r-no-py"
            no_py_dir.mkdir(parents=True)
            (no_py_dir / ".runner").write_text(json.dumps({"agentName": "no-py-runner"}), encoding="utf-8")
            (no_py_dir / ".env").write_text("USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\n", encoding="utf-8")
            no_py_rep = runners.run_runners_status(home=no_py_home, current_version="1.8.0", env={"HOME": str(no_py_home)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", ""))
            self.assertEqual((no_py_rep["ok"], no_py_rep["healthy"], any("missing CODE_MOWER_PYTHON" in i for i in no_py_rep["issues"])), (True, False, True))
            # Directory enumeration PermissionError is converted into RunnerError (never a raw traceback)
            with mock.patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
                with self.assertRaisesRegex(runners.RunnerError, "cannot inspect runners directory"):
                    runners.run_runners_status(home=no_py_home, current_version="1.8.0", env={"HOME": str(no_py_home)})
                with self.assertRaisesRegex(runners.RunnerError, "cannot inspect runners directory"):
                    runners.detect_local_runner_venv(home=no_py_home, env={"HOME": str(no_py_home)})
            # Unreadable / invalid-UTF-8 .env fails closed across status, upgrade, add, and self-update discovery
            (no_py_dir / ".env").write_bytes(b"\xff\xfeCODE_MOWER_PYTHON=/opt/venv/bin/python\n")
            bad_env_st = runners.run_runners_status(home=no_py_home, current_version="1.8.0", env={"HOME": str(no_py_home)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", ""))
            bad_env_ov = runners.run_runners_status(home=no_py_home, venv_path=no_py_home / ".local/share/code-mower/audit-runner-venv", current_version="1.8.0", env={"HOME": str(no_py_home)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", ""))
            self.assertEqual((bad_env_st["healthy"], any("unreadable .env file" in i for i in bad_env_st["issues"]), bad_env_ov["healthy"], any("unreadable .env file" in i for i in bad_env_ov["issues"])), (False, True, False, True))
            with self.assertRaisesRegex(runners.RunnerError, "unreadable .env file"):
                runners.upgrade_runner_venv(target="1.9.0", dry_run=True, home=no_py_home, env={"HOME": str(no_py_home)})
            with self.assertRaisesRegex(runners.RunnerError, "unreadable .env file"):
                runners.run_runners_add(repo="owner/demo", name="r-new", dry_run=True, home=no_py_home, env={"HOME": str(no_py_home)})
            with self.assertRaisesRegex(runners.RunnerError, "unreadable .env file"):
                runners.detect_local_runner_venv(home=no_py_home, env={"HOME": str(no_py_home)})
            # Inaccessible systemd-managed runner outside default dir propagates RunnerError instead of being silently dropped
            orig_lstat = os.lstat

            def _deny_r3(path, *a, **kw):
                if str(r3) in str(path):
                    raise PermissionError("runner dir denied")
                return orig_lstat(path, *a, **kw)

            with mock.patch.object(runners.os, "lstat", side_effect=_deny_r3):
                with self.assertRaisesRegex(runners.RunnerError, "runner dir denied"):
                    runners.run_runners_status(home=home, current_version="1.8.0", env={"HOME": str(home)})
            # Another OS user's /etc/systemd/system unit AND a system unit omitting User= (defaults to root) are skipped when running non-root
            other_dir, root_dir_svc = home / "other-user-runner", home / "root-owned-runner"
            other_dir.mkdir(parents=True)
            root_dir_svc.mkdir(parents=True)
            (sys_sd / "actions.runner.other-user.service").write_text(f"[Service]\nUser=other-svc-acct\nWorkingDirectory={other_dir}\n", encoding="utf-8")
            (sys_sd / "actions.runner.root-default.service").write_text(f"[Service]\nWorkingDirectory={root_dir_svc}\n", encoding="utf-8")

            def _deny_other(path, *a, **kw):
                if str(other_dir) in str(path) or str(root_dir_svc) in str(path):
                    raise PermissionError("other user denied")
                return orig_lstat(path, *a, **kw)

            with mock.patch.object(runners.os, "lstat", side_effect=_deny_other), mock.patch.object(runners.os, "geteuid", return_value=1000, create=True), mock.patch.object(runners, "_current_username", return_value="runner-owner"):
                other_rep = runners.run_runners_status(home=home, current_version="1.8.0", env={"HOME": str(home)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", ""))
                self.assertFalse(any(r["directory"] in {str(other_dir), str(root_dir_svc)} for r in other_rep["runners"]))
                self.assertEqual(runners.detect_local_runner_venv(home=home, env={"HOME": str(home)}), Path(os.path.abspath(str(venv))))
            # Unrelated generic GitHub Actions runner (outside code-mower-audit-runners, no CODE_MOWER_PYTHON or code-mower-audit label) is ignored by self-update's detect_local_runner_venv()
            generic_home = home / "generic-runner-home"
            generic_runner = generic_home / "actions-runner"
            (generic_home / "Library/LaunchAgents").mkdir(parents=True)
            generic_runner.mkdir(parents=True)
            (generic_runner / ".runner").write_text(json.dumps({"agentName": "generic-ci"}), encoding="utf-8")
            (generic_runner / ".env").write_bytes(b"\xff\xfeUNRELATED=1\n")
            (generic_home / "Library/LaunchAgents/actions.runner.generic-ci.plist").write_bytes(plistlib.dumps({"Label": "actions.runner.generic-ci", "WorkingDirectory": str(generic_runner), "SessionCreate": True}))
            self.assertEqual(runners.detect_local_runner_venv(home=generic_home, env={"HOME": str(generic_home)}), Path(os.path.abspath(str(venv))))
            with mock.patch.object(runners, "SYSTEM_SYSTEMD_DIR", generic_home / "empty-etc-systemd"):
                self.assertIsNone(runners.detect_local_runner_venv(home=generic_home, env={"HOME": str(generic_home)}))
                # Host with a healthy Code Mower runner AND an unrelated generic CI runner (lacking CODE_MOWER_PYTHON/service env vars + with SessionCreate=true) is healthy=True while listing both runners
                gh_venv = _make_venv(generic_home)
                cm_ok = generic_home / "code-mower-audit-runners/r-healthy"
                cm_ok.mkdir(parents=True)
                (cm_ok / ".runner").write_text(json.dumps({"agentName": "r-healthy"}), encoding="utf-8")
                (cm_ok / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={gh_venv / 'bin/python'}\n", encoding="utf-8")
                # Extracted-but-unconfigured sibling runner directory (config.sh only, no .runner/.credentials) does NOT mark status unhealthy for missing required service env vars
                unconf_sib = generic_home / "code-mower-audit-runners/r-extracted"
                unconf_sib.mkdir(parents=True)
                (unconf_sib / "config.sh").write_text("#!/bin/sh\n", encoding="utf-8")
                mixed_st = runners.run_runners_status(home=generic_home, current_version="1.8.0", env={"HOME": str(generic_home)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", ""))
                mixed_by_name = {r["name"]: r for r in mixed_st["runners"]}
                self.assertEqual((mixed_st["healthy"], mixed_st["runner_count"], mixed_by_name["r-healthy"]["code_mower_runner"], mixed_by_name["generic-ci"]["code_mower_runner"], mixed_st["issues"]), (True, 3, True, False, []))
                # Case-insensitive audit runner label (`Code-Mower-Audit`) is recognized during discovery
                self.assertTrue(runners._is_code_mower_runner({"directory": str(generic_runner), "labels": ["self-hosted", "Code-Mower-Audit"]}, home=generic_home))

    def test_upgrade_and_add_flows_token_isolation_and_cli_dispatch(self) -> None:
        with TemporaryDirectory() as tmp:
            home, venv = Path(tmp), _make_venv(Path(tmp))
            r1 = home / "code-mower-audit-runners/r1"
            r1.mkdir(parents=True)
            (r1 / ".runner").write_text(json.dumps({"agentName": "r1"}), encoding="utf-8")
            dry_calls, step, exec_calls = [], {"upgraded": False}, []
            dry = runners.upgrade_runner_venv(venv_path=venv, target="1.9.0", dry_run=True, home=home, env={"HOME": str(home)}, run=lambda argv, **_kw: (dry_calls.append(list(argv)), subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", ""))[1])
            self.assertEqual((dry["ok"], dry["status"], dry["before_version"], dry["affected_runners"], dry["command"], len(dry_calls)), (True, "dry_run", "1.8.0", ["r1"], [str(venv / "bin/python"), "-P", "-m", "pip", "install", "--no-cache-dir", "--upgrade", "code-mower==1.9.0"], 1))
            up = runners.upgrade_runner_venv(venv_path=venv, target="1.9.0", home=home, env={"HOME": str(home)}, run=lambda argv, shell=True, **_kw: (exec_calls.append((list(argv), shell)), subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n" if step["upgraded"] else "code-mower 1.8.0\n", "") if "--version" in argv else (step.update(upgraded=True) or subprocess.CompletedProcess(argv, 0, "ok\n", "")))[1])
            self.assertEqual((up["ok"], up["status"], up["before_version"], up["after_version"], all(s is False for _, s in exec_calls)), (True, "updated", "1.8.0", "1.9.0", True))
            self.assertIn("1.8.0 -> 1.9.0", runners.render_runners_text(up))
            self.assertEqual(runners.upgrade_runner_venv(venv_path=venv, target="1.9.0", home=home, env={"HOME": str(home)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n" if "--version" in argv else "ok\n", ""))["status"], "verification_failed")
            (home / "venv-link").symlink_to(venv)
            self.assertRaises(runners.RunnerError, runners.upgrade_runner_venv, venv_path=home / "venv-link", home=home)
            no_run = mock.Mock(side_effect=AssertionError("must not call subprocess"))
            self.assertEqual(runners.run_runners_add(repo="owner/demo", name="mac-demo", dry_run=True, home=home, env={"HOME": str(home)}, run=no_run)["status"], "dry_run")
            # Missing config.sh fails with RUNNER_BINARIES_MISSING before minting token
            with self.assertRaisesRegex(runners.RunnerError, "RUNNER_BINARIES_MISSING"):
                runners.run_runners_add(repo="owner/demo", name="mac-demo", home=home, env={"HOME": str(home)}, run=no_run)
            existing = home / "code-mower-audit-runners/mac-demo"
            existing.mkdir(parents=True)
            (existing / "config.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            (existing / ".runner").write_text(json.dumps({"agentName": "mac-demo"}), encoding="utf-8")
            # Locally configured runner dir (.runner present) is refused BOTH with and without --replace before minting token
            for repl in (False, True):
                with self.assertRaisesRegex(runners.RunnerError, "config.sh remove"):
                    runners.run_runners_add(repo="owner/demo", name="mac-demo", replace=repl, home=home, env={"HOME": str(home)}, run=no_run)
            (existing / ".runner").unlink()
            # Invalid/missing shared venv is rejected before minting token; non-executable bin/python is rejected
            self.assertRaises(runners.RunnerError, runners.run_runners_add, repo="owner/demo", name="mac-demo", venv_path=home / "no-such-venv", home=home, env={"HOME": str(home)}, run=no_run)
            non_exec_venv = _make_venv(home, "non-exec-venv")
            os.chmod(non_exec_venv / "bin/python", 0o644)
            with self.assertRaisesRegex(runners.RunnerError, "executable python binary"):
                runners.upgrade_runner_venv(venv_path=non_exec_venv, target="1.9.0", dry_run=True, home=home, env={"HOME": str(home)})
            with self.assertRaisesRegex(runners.RunnerError, "executable python binary"):
                runners.run_runners_add(repo="owner/demo", name="mac-demo", venv_path=non_exec_venv, home=home, env={"HOME": str(home)}, run=no_run)
            # Invalid UTF-8 in existing <runner_dir>/.env fails BEFORE probing venv, minting registration token, or invoking config.sh
            (existing / ".env").write_bytes(b"\xff\xfeBROKEN=1\n")
            with self.assertRaisesRegex(runners.RunnerError, "failed to read existing"):
                runners.run_runners_add(repo="owner/demo", name="mac-demo", venv_path=venv, home=home, env={"HOME": str(home)}, run=no_run)
            (existing / ".env").unlink()
            no_run.assert_not_called()
            # Unprovisioned venv (python exists but code-mower runtime not installed) fails BEFORE minting registration token
            unprov_calls: list[list[str]] = []
            with self.assertRaisesRegex(runners.RunnerError, "VENV_UNPROVISIONED"):
                runners.run_runners_add(repo="owner/demo", name="mac-demo", venv_path=venv, home=home, env={"HOME": str(home)}, run=lambda argv, **_kw: (unprov_calls.append(list(argv)), subprocess.CompletedProcess(argv, 1, "", "ModuleNotFoundError: No module named 'code_mower'\n"))[1])
            self.assertEqual((len(unprov_calls), any(c[0] == "gh" for c in unprov_calls)), (1, False))
            (home / "Library/LaunchAgents").mkdir(parents=True)
            plist_path = home / "Library/LaunchAgents/actions.runner.owner-demo.plist"
            plist_path.write_bytes(plistlib.dumps({"Label": "actions.runner.owner-demo", "WorkingDirectory": str(existing), "SessionCreate": True}))
            # Pre-existing project Codex review dependency venv in .env must be preserved untouched by `runners add`
            project_dep_venv = str(home / "project-deps-venv")
            (existing / ".env").write_text(f"CODEX_AUDIT_VENV_PATH={project_dep_venv}\n", encoding="utf-8")
            minted, seen_calls = "reg-tok-98765", []
            rel_runners_dir = os.path.relpath(existing.parent, Path.cwd())
            rel_venv_path = os.path.relpath(venv, Path.cwd())
            dry_rel = runners.run_runners_add(repo="owner/demo", name="mac-demo", venv_path=rel_venv_path, dry_run=True, home=home, env={"HOME": str(home)}, run=no_run)
            self.assertEqual((os.path.isabs(dry_rel["venv_path"]), dry_rel["venv_path"], dry_rel["executed_steps"]), (True, os.path.abspath(str(venv)), []))
            # Atomic write failure (e.g. disk full in tempfile.mkstemp) after config.sh converts cleanly into RunnerError
            with mock.patch.object(runners.tempfile, "mkstemp", side_effect=OSError("No space left on device")):
                with self.assertRaisesRegex(runners.RunnerError, "No space left on device"):
                    runners.run_runners_add(repo="owner/demo", name="mac-demo", runners_dir=rel_runners_dir, venv_path=rel_venv_path, replace=True, home=home, env={"HOME": str(home)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n" if "--version" in argv else (json.dumps({"token": minted}) if argv[0] == "gh" else "ok\n"), ""))
            with mock.patch.object(runners.sys, "platform", "darwin"), mock.patch.object(runners.platform, "machine", return_value="arm64"):
                res = runners.run_runners_add(repo="owner/demo", name="mac-demo", runners_dir=rel_runners_dir, venv_path=rel_venv_path, replace=True, home=home, env={"HOME": str(home)}, run=lambda argv, shell=True, env=None, cwd=None, **_kw: (seen_calls.append((list(argv), dict(env) if env else None, shell, cwd)), subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n" if "--version" in argv else (json.dumps({"token": minted}) if argv[0] == "gh" else "ok\n"), ""))[1])
            self.assertEqual((res["ok"], res["status"], res["token_minted"], res["env_written"], res["config_executed"], res["session_create_stripped"]), (True, "configured", True, True, True, [str(plist_path)]))
            self.assertTrue(len(res["executed_steps"]) >= 3 and any("gh variable set" in s for s in res["manual_follow_up"]) and not any("gh variable set" in s for s in res["executed_steps"]))
            # Manual follow-up uses absolute paths everywhere (even with relative --runners-dir), preserves --runners-dir and --venv-path in runners status, verifies against repo --config /path/to/code-mower.yml (never --packaged-starter), and splits install, runner-scoped SessionCreate removal, start, label sync, readiness check, and variable enablement
            mfu, abs_dir, abs_root, abs_venv = res["manual_follow_up"], str(existing.resolve()), str(existing.parent.resolve()), os.path.abspath(str(venv))
            self.assertTrue(abs_dir in mfu[0] and "./svc.sh install" in mfu[0] and "sudo " not in mfu[0] and "./svc.sh start" not in mfu[0])
            self.assertTrue("SessionCreate" in mfu[1] and "PlistBuddy -c 'Print :WorkingDirectory'" in mfu[1] and abs_dir in mfu[1] and "grep -Fq" not in mfu[1])
            self.assertTrue(abs_dir in mfu[2] and "./svc.sh start" in mfu[2] and "sudo " not in mfu[2] and "owner_surface.local_audit_runner_labels" in mfu[3] and "owner_surface.local_audit_runner_label" in mfu[3] and "local_audit_runner_enabled_var" not in mfu[3])
            self.assertTrue(f"{abs_dir}/.env" in mfu[4] and f"--runners-dir {abs_root}" in mfu[4] and f"--venv-path {abs_venv}" in mfu[4] and "runners status" in mfu[4] and "get('healthy') is True" in mfu[4] and "doctor /path/to/code-mower.yml --runner --runner-env-file" in mfu[4] and "--config" not in mfu[4] and "--packaged-starter" not in mfu[4] and "gh api --paginate repos/owner/demo/actions/runners" in mfu[4] and '.status == "online"' in mfu[4] and "ascii_downcase" in mfu[4] and "| grep -qx ok" in mfu[4] and "gh variable set" in mfu[5])
            # Verify the emitted `code-mower doctor ...` segment parses cleanly through doctor.main()'s CLI parser (positional config path)
            doc_cmd = next(part.strip() for part in mfu[4].split("&&") if part.strip().startswith("code-mower doctor "))
            doc_argv = shlex.split(doc_cmd)[2:]
            with mock.patch.object(doctor, "run_doctor", return_value=mock.Mock(checks=(), failures=(), warnings=(), as_dict=lambda: {"ok": True})) as mock_run_doc, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(doctor.main([*doc_argv, "--json"]), 0)
            self.assertEqual((mock_run_doc.call_args.kwargs["config_path"], mock_run_doc.call_args.kwargs["runner"]), (Path("/path/to/code-mower.yml"), True))
            # Verify the emitted status gate snippet exits 0 only on healthy=True and exits 1 on healthy=False
            status_py = mfu[4].split('python3 -c "', 1)[1].split('"', 1)[0]
            self.assertEqual((subprocess.run([runners.sys.executable, "-c", status_py], input='{"healthy": true}', text=True, check=False).returncode, subprocess.run([runners.sys.executable, "-c", status_py], input='{"healthy": false}', text=True, check=False).returncode), (0, 1))
            # Runner directory containing XML-special '&' uses parsed PlistBuddy WorkingDirectory comparison on macOS, while Linux emits sudo ./svc.sh install/start + Linux/X64 labels without PlistBuddy
            amp_dir = home / "runners&ops"
            with mock.patch.object(runners.sys, "platform", "darwin"), mock.patch.object(runners.platform, "machine", return_value="arm64"):
                amp_plan = runners.run_runners_add(repo="owner/demo", name="mac-amp", runners_dir=amp_dir, enabled_var="CUSTOM_AUDIT_RUNNER_ENABLED", dry_run=True, home=home, env={"HOME": str(home)}, run=no_run)
                custom_mac_plan = runners.run_runners_add(repo="owner/demo", name="mac-custom", labels="self-hosted,macOS,custom-audit", runners_dir=amp_dir, dry_run=True, home=home, env={"HOME": str(home)}, run=no_run)
            amp_abs = str((amp_dir / "mac-amp").resolve())
            self.assertTrue("PlistBuddy -c 'Print :WorkingDirectory'" in amp_plan["manual_follow_up"][1] and f"'{amp_abs}'" in amp_plan["manual_follow_up"][1] and "<string>" not in amp_plan["manual_follow_up"][1] and "gh variable set CUSTOM_AUDIT_RUNNER_ENABLED " in amp_plan["manual_follow_up"][5])
            # Custom macOS labels use repo config; `--labels custom-audit` automatically prepends `self-hosted`
            cm_mfu = custom_mac_plan["manual_follow_up"]
            self.assertEqual(("owner_surface.local_audit_runner_labels" in cm_mfu[3], "doctor /path/to/code-mower.yml --runner --runner-env-file" in cm_mfu[4] and "--packaged-starter" not in cm_mfu[4]), (True, True))
            bare_lbl_plan = runners.run_runners_add(repo="owner/demo", name="bare-lbl", labels="custom-audit", runners_dir=amp_dir, dry_run=True, home=home, env={"HOME": str(home)}, run=no_run)
            self.assertEqual((bare_lbl_plan["labels"], any('["self-hosted", "custom-audit"]' in s for s in bare_lbl_plan["manual_follow_up"])), (["self-hosted", "custom-audit"], True))
            with mock.patch.object(runners.sys, "platform", "linux"), mock.patch.object(runners.platform, "machine", return_value="x86_64"):
                lin_plan = runners.run_runners_add(repo="owner/demo", name="lin-demo", runners_dir=amp_dir, enabled_var="CUSTOM_AUDIT_RUNNER_ENABLED", dry_run=True, home=home, env={"HOME": str(home)}, run=no_run)
            lin_mfu = lin_plan["manual_follow_up"]
            self.assertEqual((lin_plan["labels"], len(lin_mfu), "sudo ./svc.sh install" in lin_mfu[0], "sudo ./svc.sh start" in lin_mfu[1], any("PlistBuddy" in s for s in lin_mfu), "owner_surface.local_audit_runner_labels" in lin_mfu[2] and "owner_surface.local_audit_runner_label" in lin_mfu[2] and "owner_surface.local_audit_runner_enabled_var: CUSTOM_AUDIT_RUNNER_ENABLED" in lin_mfu[2] and "code-mower init --apply" in lin_mfu[2], "doctor /path/to/code-mower.yml --runner --runner-env-file" in lin_mfu[3] and "--packaged-starter" not in lin_mfu[3] and "| grep -qx ok" in lin_mfu[3], "gh variable set CUSTOM_AUDIT_RUNNER_ENABLED " in lin_mfu[4]), (["self-hosted", "Linux", "X64", "code-mower-audit"], 5, True, True, False, True, True, True))
            self.assertIn("Next manual steps:", runners.render_runners_text(res))
            self.assertEqual(("--version" in seen_calls[0][0], seen_calls[1][0], seen_calls[2][0][0], seen_calls[2][3], seen_calls[2][2], (seen_calls[2][1] or {}).get("ACTIONS_RUNNER_INPUT_TOKEN")), (True, ["gh", "api", "-X", "POST", "repos/owner/demo/actions/runners/registration-token"], str((existing / "config.sh").resolve()), str(existing.resolve()), False, minted))
            self.assertNotIn(minted, " ".join(seen_calls[2][0]) + json.dumps(res) + runners.render_runners_text(res))
            env_text = (existing / ".env").read_text(encoding="utf-8")
            expected_py, mac_labels = os.path.abspath(str(venv / "bin/python")), "self-hosted,macOS,ARM64,code-mower-audit"
            self.assertEqual((f"CODEX_AUDIT_VENV_PATH={project_dep_venv}" in env_text, f"CODEX_AUDIT_VENV_PATH={os.path.abspath(str(venv))}" in env_text, f"CODE_MOWER_PYTHON={expected_py}" in env_text, f"CODE_MOWER_RUNNER_LABELS={mac_labels}" in env_text, stat.S_IMODE(os.lstat(existing / ".env").st_mode), "SessionCreate" in plistlib.loads(plist_path.read_bytes())), (True, False, True, True, 0o600, False))
            # Persisted labels + required service env vars make the newly onboarded runner immediately healthy; distinct CODEX_AUDIT_VENV_PATH does not cause a conflict
            inv = runners.run_runners_status(home=home, runners_dir=existing.parent, current_version="1.9.0", env={"HOME": str(home)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n", ""))
            onboarded = next(r for r in inv["runners"] if r["directory"] == str(existing))
            self.assertEqual((inv["venv_path"], onboarded["venv_path"], onboarded["labels"], onboarded["missing_required_env"], onboarded["python_path"]), (os.path.abspath(str(venv)), os.path.abspath(str(venv)), mac_labels.split(","), [], expected_py))
            # Shared venv discovery recognizes CODE_MOWER_PYTHON (validating exact executable), ignores ambient shell CODE_MOWER_PYTHON and CODEX_AUDIT_VENV_PATH, honors CODE_MOWER_RUNNER_VENV, rejects invalid runner CODE_MOWER_PYTHON, excludes unconfigured onboarding dir from conflict checks, filters affected_runners, and reuses discovered venv on add
            custom_v1, custom_v2 = _make_venv(home, "venv-custom-1"), _make_venv(home, "venv-custom-2")
            fake_sys_prefix = home / "fake-homebrew"
            (fake_sys_prefix / "bin").mkdir(parents=True)
            (fake_sys_prefix / "bin/python3").write_text("", encoding="utf-8")
            os.chmod(fake_sys_prefix / "bin/python3", 0o755)
            with self.assertRaisesRegex(runners.RunnerError, "pyvenv.cfg"):
                runners.upgrade_runner_venv(venv_path=fake_sys_prefix, target="1.9.0", dry_run=True, home=home, env={"HOME": str(home)})
            # Ambient shell CODE_MOWER_PYTHON and CODEX_AUDIT_VENV_PATH are NOT treated as runner-venv overrides, while CODE_MOWER_RUNNER_VENV is
            self.assertEqual(runners.resolve_runner_venv_path(home=home, env={"HOME": str(home), "CODE_MOWER_PYTHON": str(fake_sys_prefix / "bin/python3"), "CODEX_AUDIT_VENV_PATH": str(custom_v2)}), venv)
            self.assertEqual(runners.resolve_runner_venv_path(home=home, env={"HOME": str(home), "CODE_MOWER_RUNNER_VENV": str(custom_v1)}), custom_v1)
            # Non-absolute CODE_MOWER_PYTHON (~ or relative path) in runner .env is rejected (.env does not expand ~ or relative paths)
            for rel_py in ("~/.local/share/code-mower/audit-runner-venv/bin/python", "./venv/bin/python"):
                (r1 / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={rel_py}\n", encoding="utf-8")
                with self.assertRaisesRegex(runners.RunnerError, "must be an absolute path"):
                    runners.upgrade_runner_venv(target="1.9.0", dry_run=True, home=home, env={"HOME": str(home)})
            # Non-Python binary basename (e.g. bin/pip) in CODE_MOWER_PYTHON is rejected
            (r1 / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={custom_v1 / 'bin/pip'}\n", encoding="utf-8")
            with self.assertRaisesRegex(runners.RunnerError, "not a Python interpreter"):
                runners.upgrade_runner_venv(target="1.9.0", dry_run=True, home=home, env={"HOME": str(home)})
            # Exact configured interpreter (e.g. bin/python3.12) is probed directly during `runners status`
            py312 = custom_v1 / "bin/python3.12"
            py312.write_text("", encoding="utf-8")
            os.chmod(py312, 0o755)
            (r1 / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={py312}\n", encoding="utf-8")
            probed_bins: list[str] = []
            py312_rep = runners.run_runners_status(home=home, venv_path=custom_v1, current_version="1.9.0", env={"HOME": str(home)}, run=lambda argv, **_kw: (probed_bins.append(argv[0]), subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n" if argv[0].endswith("python3.12") else "code-mower 1.9.0\n", ""))[1])
            self.assertEqual((str(py312) in probed_bins, py312_rep["healthy"], py312_rep["version_drift"], any("python3.12" in i and "1.8.0" in i for i in py312_rep["issues"])), (True, False, True, True))
            # `runners upgrade` probes, upgrades via `<interpreter> -m pip`, and verifies the exact configured interpreter (e.g. bin/python3.12 at 1.8.0 even when bin/python is already 1.9.0)
            py312_cmds, py312_state = [], {"upgraded": False}
            py312_fail = runners.upgrade_runner_venv(venv_path=custom_v1, target="1.9.0", home=home, env={"HOME": str(home)}, run=lambda argv, **_kw: (py312_cmds.append(list(argv)), subprocess.CompletedProcess(argv, 0, ("code-mower 1.8.0\n" if argv[0].endswith("python3.12") else "code-mower 1.9.0\n") if "--version" in argv else "ok\n", ""))[1])
            self.assertEqual((py312_fail["ok"], py312_fail["status"], [str(py312), "-P", "-m", "pip", "install", "--no-cache-dir", "--upgrade", "code-mower==1.9.0"] in py312_cmds), (False, "verification_failed", True))
            py312_ok = runners.upgrade_runner_venv(venv_path=custom_v1, target="1.9.0", home=home, env={"HOME": str(home)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, ("code-mower 1.9.0\n" if (py312_state["upgraded"] or not argv[0].endswith("python3.12")) else "code-mower 1.8.0\n"), "") if "--version" in argv else (py312_state.update(upgraded=True) or subprocess.CompletedProcess(argv, 0, "ok\n", "")))
            self.assertEqual((py312_ok["ok"], py312_ok["status"], py312_ok["before_version"], py312_ok["after_version"]), (True, "updated", "1.8.0", "1.9.0"))
            # Default bin/python (1.7.0) is checked, upgraded, and verified ALONGSIDE configured bin/python3.12 (1.8.0) when both differ from target
            both_cmds, both_upgraded = [], set()

            def _both_run(argv, **_kw):
                both_cmds.append(list(argv))
                if "--version" in argv:
                    ver = "1.9.0" if argv[0] in both_upgraded else ("1.8.0" if argv[0].endswith("python3.12") else "1.7.0")
                    return subprocess.CompletedProcess(argv, 0, f"code-mower {ver}\n", "")
                both_upgraded.add(argv[0])
                return subprocess.CompletedProcess(argv, 0, "ok\n", "")

            both_dry = runners.upgrade_runner_venv(venv_path=custom_v1, target="1.9.0", dry_run=True, home=home, env={"HOME": str(home)}, run=_both_run)
            self.assertEqual(sorted(c[0] for c in both_dry["commands"]), sorted([str(custom_v1 / "bin/python"), str(py312)]))
            both_dry_text = runners.render_runners_text(both_dry)
            self.assertTrue(str(py312) in both_dry_text and str(custom_v1 / "bin/python") in both_dry_text)
            both_cmds.clear()
            both_res = runners.upgrade_runner_venv(venv_path=custom_v1, target="1.9.0", home=home, env={"HOME": str(home)}, run=_both_run)
            self.assertEqual((both_res["ok"], both_res["status"], both_res["before_version"], both_res["after_version"], sorted(c[0] for c in both_cmds if "install" in c)), (True, "updated", "1.7.0", "1.9.0", sorted([str(custom_v1 / "bin/python"), str(py312)])))
            # With allow_downgrade=False and two configured interpreters (bin/python at 2.0.0, bin/python3.12 at 1.8.0), only bin/python3.12 upgrades to 1.9.0 (never downgrades 2.0.0) and reports explicit ahead_of_target version_drift for bin/python
            (existing / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={custom_v1 / 'bin/python'}\n", encoding="utf-8")
            (existing / ".runner").write_text(json.dumps({"agentName": "mac-demo"}), encoding="utf-8")
            nd_cmds, nd_state = [], {"upgraded": False}
            nd_res = runners.upgrade_runner_venv(venv_path=custom_v1, target="1.9.0", allow_downgrade=False, home=home, env={"HOME": str(home)}, run=lambda argv, **_kw: (nd_cmds.append(list(argv)), subprocess.CompletedProcess(argv, 0, ("code-mower 1.9.0\n" if nd_state["upgraded"] else "code-mower 1.8.0\n") if argv[0].endswith("python3.12") else "code-mower 2.0.0\n", "") if "--version" in argv else (nd_state.update(upgraded=True) or subprocess.CompletedProcess(argv, 0, "ok\n", "")))[1])
            self.assertEqual((nd_res["ok"], nd_res["status"], nd_res["version_drift"], nd_res["before_version"], nd_res["after_version"], [c[0] for c in nd_cmds if "install" in c], str(custom_v1 / "bin/python") in nd_res["ahead_interpreters"]), (False, "ahead_of_target", True, "1.8.0", "1.9.0", [str(py312)], True))
            # Missing specific Python executable inside a valid venv (e.g. bin/python3.11) is rejected
            (r1 / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={custom_v1 / 'bin/python3.11'}\n", encoding="utf-8")
            (existing / ".env").write_text("USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\n", encoding="utf-8")
            (existing / ".runner").write_text(json.dumps({"agentName": "mac-demo"}), encoding="utf-8")
            bad_py_status = runners.run_runners_status(home=home, current_version="1.9.0", env={"HOME": str(home)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n", ""))
            self.assertEqual((bad_py_status["healthy"], any("invalid CODE_MOWER_PYTHON" in i for i in bad_py_status["issues"])), (False, True))
            # Explicit --venv-path or CODE_MOWER_RUNNER_VENV override on `runners status` MUST still surface per-runner invalid CODE_MOWER_PYTHON issues
            bad_py_flag = runners.run_runners_status(home=home, venv_path=venv, current_version="1.9.0", env={"HOME": str(home)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n", ""))
            bad_py_env = runners.run_runners_status(home=home, current_version="1.9.0", env={"HOME": str(home), "CODE_MOWER_RUNNER_VENV": str(venv)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n", ""))
            self.assertEqual((bad_py_flag["healthy"], any("invalid CODE_MOWER_PYTHON" in i for i in bad_py_flag["issues"]), bad_py_env["healthy"], any("invalid CODE_MOWER_PYTHON" in i for i in bad_py_env["issues"])), (False, True, False, True))
            with self.assertRaisesRegex(runners.RunnerError, "invalid CODE_MOWER_PYTHON"):
                runners.upgrade_runner_venv(target="1.9.0", dry_run=True, home=home, env={"HOME": str(home)})
            (r1 / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={custom_v1 / 'bin/python'}\n", encoding="utf-8")
            with self.assertRaisesRegex(runners.RunnerError, "conflicting runner venv"):
                runners.upgrade_runner_venv(target="1.9.0", dry_run=True, home=home, env={"HOME": str(home)})
            with self.assertRaisesRegex(runners.RunnerError, "conflicting runner venv"):
                runners.run_runners_add(repo="owner/demo2", name="mac-demo-2", dry_run=True, home=home, env={"HOME": str(home)})
            # Explicit --venv-path filters affected_runners strictly to runners using that venv
            scoped_up = runners.upgrade_runner_venv(venv_path=custom_v1, target="1.9.0", dry_run=True, home=home, env={"HOME": str(home)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", ""))
            self.assertEqual(scoped_up["affected_runners"], ["r1"])
            (existing / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={custom_v1 / 'bin/python'}\nCODEX_AUDIT_VENV_PATH={custom_v2}\n", encoding="utf-8")
            disc_up = runners.upgrade_runner_venv(target="1.9.0", dry_run=True, home=home, env={"HOME": str(home)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", ""))
            self.assertEqual((disc_up["venv_path"], disc_up["affected_runners"]), (os.path.abspath(str(custom_v1)), ["mac-demo", "r1"]))
            # Two runners referencing the same venv via a symlinked parent directory alias (equivalent realpath) do NOT conflict
            alias_parent = home / "venv-parent-alias"
            alias_parent.symlink_to(custom_v1.parent)
            (existing / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={alias_parent / custom_v1.name / 'bin/python'}\n", encoding="utf-8")
            alias_up = runners.upgrade_runner_venv(target="1.9.0", dry_run=True, home=home, env={"HOME": str(home)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", ""))
            self.assertEqual((os.path.realpath(alias_up["venv_path"]), alias_up["affected_runners"]), (os.path.realpath(str(custom_v1)), ["mac-demo", "r1"]))
            (existing / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={custom_v1 / 'bin/python'}\nCODEX_AUDIT_VENV_PATH={custom_v2}\n", encoding="utf-8")
            # Unconfigured unpacked target dir (has config.sh, no .runner/.env) AND unrelated generic CI runner (outside code-mower-audit-runners, no CODE_MOWER_PYTHON or code-mower-audit label) are excluded from conflict detection and affected_runners
            unpacked = home / "code-mower-audit-runners/mac-demo-2"
            unpacked.mkdir(parents=True)
            (unpacked / "config.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            unrelated = home / "actions-runner-generic"
            unrelated.mkdir(parents=True)
            (unrelated / ".runner").write_text(json.dumps({"agentName": "generic-ci"}), encoding="utf-8")
            (home / "Library/LaunchAgents/actions.runner.generic-ci.plist").write_bytes(plistlib.dumps({"Label": "actions.runner.generic-ci", "WorkingDirectory": str(unrelated)}))
            disc_up_gen = runners.upgrade_runner_venv(target="1.9.0", dry_run=True, home=home, env={"HOME": str(home)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", ""))
            disc_add = runners.run_runners_add(repo="owner/demo2", name="mac-demo-2", dry_run=True, home=home, env={"HOME": str(home)}, run=no_run)
            self.assertEqual((disc_up_gen["venv_path"], disc_up_gen["affected_runners"], disc_add["venv_path"]), (os.path.abspath(str(custom_v1)), ["mac-demo", "r1"], os.path.abspath(str(custom_v1))))
            (home / "Library/LaunchAgents/actions.runner.generic-ci.plist").unlink()
            # Inter-runner conflict: two configured runners with distinct CODE_MOWER_PYTHON venvs
            (existing / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={custom_v2 / 'bin/python'}\n", encoding="utf-8")
            with self.assertRaisesRegex(runners.RunnerError, "conflicting runner venv"):
                runners.upgrade_runner_venv(target="1.9.0", dry_run=True, home=home, env={"HOME": str(home)})
            # Out-of-override venv drift: --venv-path selects up-to-date custom_v2 (1.9.0) while r1 uses outdated custom_v1 (1.7.0)
            drift_rep = runners.run_runners_status(home=home, venv_path=custom_v2, current_version="1.9.0", env={"HOME": str(home)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.7.0\n" if str(custom_v1) in argv[0] else "code-mower 1.9.0\n", ""))
            r1_drift = next(r for r in drift_rep["runners"] if r["name"] == "r1")
            self.assertEqual((drift_rep["healthy"], drift_rep["version_drift"], r1_drift.get("uses_different_venv"), r1_drift.get("venv_version"), any("r1" in i and "1.7.0" in i for i in drift_rep["issues"])), (False, True, True, "1.7.0", True))
            # Documented legacy ~/.local/share/code-mower/audit-venv fallback when audit-runner-venv is absent
            leg_home = home / "legacy-home"
            leg_venv = _make_venv(leg_home, ".local/share/code-mower/audit-venv")
            self.assertEqual(runners.resolve_runner_venv_path(home=leg_home, env={"HOME": str(leg_home)}), leg_venv)
        with TemporaryDirectory() as cli_home, mock.patch.dict(os.environ, {"HOME": cli_home}, clear=False):
            os.environ.pop("CODE_MOWER_RUNNER_VENV", None)
            for argv, rc, key, exp in ((["runners", "status", "--host=-oProxyCommand=id", "--json"], 1, "ok", False), (["runners", "add", "--repo", "owner/demo", "--name", "demo-1", "--dry-run", "--json"], 0, "status", "dry_run")):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    self.assertEqual(cli.main(argv), rc)
                self.assertEqual(json.loads(out.getvalue())[key], exp)

    def test_runners_add_sibling_env_sync_and_ssh_local_bin_fallback(self) -> None:
        with TemporaryDirectory() as tmp:
            home, venv, review_venv = Path(tmp), _make_venv(Path(tmp)), _make_venv(Path(tmp), "shared-review-venv")
            tool_bin, world_bin = home / "tool-bin", home / "world-bin"
            for d, mode in ((tool_bin, 0o755), (world_bin, 0o777)): d.mkdir(parents=True); os.chmod(d, mode)  # noqa: E701, E702
            safe_path = f"{tool_bin}:{home / 'missing-optional-bin'}:/usr/bin:/bin"
            bad_sib, skip_sib, good_sib, target_dir = (home / f"code-mower-audit-runners/{n}" for n in ("a-unhealthy", "a-overridden-only", "b-healthy", "c-new"))
            for d in (bad_sib, skip_sib, good_sib, target_dir): d.mkdir(parents=True)  # noqa: E701
            (bad_sib / ".runner").write_text(json.dumps({"agentName": "a-unhealthy", "gitHubUrl": "https://github.com/owner/demo"}), encoding="utf-8")
            (bad_sib / ".env").write_text(f"USER=u\nCODE_MOWER_PYTHON={venv / 'bin/python'}\nCLAUDE_AUDIT_MAX_BUDGET_USD=99.00\n", encoding="utf-8")
            (skip_sib / ".runner").write_text(json.dumps({"agentName": "a-overridden-only", "gitHubUrl": "https://github.com/owner/demo"}), encoding="utf-8")
            (skip_sib / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={venv / 'bin/python'}\nCLAUDE_AUDIT_MAX_BUDGET_USD=5.00\n", encoding="utf-8")
            (good_sib / ".runner").write_text(json.dumps({"agentName": "b-healthy", "gitHubUrl": "https://github.com/owner/demo"}), encoding="utf-8")
            (good_sib / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={venv / 'bin/python'}\nPATH={safe_path}\nCODEX_AUDIT_VENV_PATH={review_venv}\nCLAUDE_AUDIT_MAX_BUDGET_USD=2.50\nCLAUDE_AUDIT_MAX_DIFF_BYTES=250000\nLANE_CODEX_EXTRA_FLAGS=\"--model gpt-5\"\nLANE_CLAUDE_EXTRA_FLAGS=--verbose\nLANE_DEVIN_EXTRA_FLAGS=--api-key fixture\nGITHUB_TOKEN=fixture-tok\nOPENAI_API_KEY=fixture-key\nRUNNER_NAME=b-healthy\n", encoding="utf-8")
            (target_dir / "config.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            (target_dir / ".env").write_text("CLAUDE_AUDIT_MAX_BUDGET_USD=1.00\n", encoding="utf-8")
            no_run = mock.Mock(side_effect=AssertionError("dry_run must not invoke subprocess"))
            dry = runners.run_runners_add(repo="owner/demo", name="c-new", dry_run=True, home=home, env={"HOME": str(home)}, run=no_run)
            expected_keys = ["CLAUDE_AUDIT_MAX_DIFF_BYTES", "CODEX_AUDIT_VENV_PATH", "LANE_CLAUDE_EXTRA_FLAGS", "LANE_CODEX_EXTRA_FLAGS", "PATH"]
            self.assertEqual((dry["synced_env_from"], dry["synced_env_keys"]), ("b-healthy", expected_keys))
            self.assertTrue("fixture-tok" not in json.dumps(dry) + runners.render_runners_text(dry) and str(tool_bin) not in json.dumps(dry) + runners.render_runners_text(dry))
            res = runners.run_runners_add(repo="owner/demo", name="c-new", home=home, env={"HOME": str(home)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.15.0\n" if "--version" in argv else (json.dumps({"token": "tok-123"}) if argv[0] == "gh" else "ok\n"), ""))
            env_text = (target_dir / ".env").read_text(encoding="utf-8")
            self.assertEqual((res["ok"], res["synced_env_from"], res["synced_env_keys"]), (True, "b-healthy", expected_keys))
            expected_path = os.pathsep.join(dict.fromkeys(os.path.realpath(p) for p in (str(tool_bin), "/usr/bin", "/bin")))
            for expected_line in ("CLAUDE_AUDIT_MAX_BUDGET_USD=1.00\n", f"PATH={expected_path}\n", f"CODEX_AUDIT_VENV_PATH={os.path.realpath(str(review_venv))}\n", "CLAUDE_AUDIT_MAX_DIFF_BYTES=250000\n", "LANE_CODEX_EXTRA_FLAGS=--model gpt-5\n", "LANE_CLAUDE_EXTRA_FLAGS=--verbose\n"): self.assertIn(expected_line, env_text)  # noqa: E701
            for forbidden in ("CLAUDE_AUDIT_MAX_BUDGET_USD=2.50", "LANE_DEVIN_EXTRA_FLAGS", "GITHUB_TOKEN", "OPENAI_API_KEY", "RUNNER_NAME", "fixture-tok", "fixture-key"): self.assertNotIn(forbidden, env_text)  # noqa: E701
            self.assertIn("Synced env keys from b-healthy:", runners.render_runners_text(res))
            # Explicit PATH written during config.sh is preserved; unsafe values & python3-only venv are rejected; unreadable sibling cannot abort add
            (path_ovr_dir := home / "code-mower-audit-runners/d-path-ovr").mkdir(parents=True)
            (path_ovr_dir / "config.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            ovr_res = runners.run_runners_add(repo="owner/demo", name="d-path-ovr", home=home, env={"HOME": str(home)}, run=lambda argv, **_kw: (None if ("--version" in argv or argv[0] == "gh") else (path_ovr_dir / ".env").write_text(f"PATH={tool_bin}:/bin\n", encoding="utf-8"), subprocess.CompletedProcess(argv, 0, "code-mower 1.15.0\n" if "--version" in argv else (json.dumps({"token": "tok-456"}) if argv[0] == "gh" else "ok\n"), ""))[1])
            self.assertTrue(f"PATH={tool_bin}:/bin\n" in (path_ovr_dir / ".env").read_text(encoding="utf-8") and "PATH" not in ovr_res["synced_env_keys"])
            (py3_only := home / "py3-only-venv/bin").mkdir(parents=True); (py3_only.parent / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")  # noqa: E702
            (py3_only / "python3").write_text("", encoding="utf-8"); os.chmod(py3_only / "python3", 0o755)  # noqa: E702
            (hop_venv := home / "hop-venv/bin").mkdir(parents=True); (hop_venv.parent / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")  # noqa: E702
            (wb_sub := world_bin / "sub").mkdir(); os.chmod(wb_sub, 0o755); os.symlink(f"{wb_sub}/..", home / "dotdot-link")  # noqa: E702
            os.symlink(review_venv / "bin", world_bin / "dir-hop"); os.symlink(world_bin / "dir-hop", home / "dir-hop-link"); os.symlink(home / "dir-hop-link/python", hop_venv / "python")  # noqa: E702
            self.assertEqual([runners._normalize_sync_env_value(k, v, runners_root_real=home / "code-mower-audit-runners") for k, v in (("PATH", f"{world_bin}:/usr/bin"), ("PATH", f"{home / 'dotdot-link'}:/usr/bin"), ("CLAUDE_AUDIT_MAX_DIFF_BYTES", "250000.5"), ("LANE_CODEX_EXTRA_FLAGS", "--header X-Key:secret"), ("CODEX_AUDIT_VENV_PATH", str(py3_only.parent)), ("CODEX_AUDIT_VENV_PATH", str(hop_venv.parent)))], [None] * 6)
            with mock.patch.object(runners, "_lstat", side_effect=runners.RunnerError("cannot inspect")):
                self.assertEqual(runners._select_sibling_sync_env([{"name": "b-healthy", "directory": str(good_sib), "configured": True, "python_path": str(venv / "bin/python"), "venv_path": str(venv), "repo": "owner/demo", "github_host": "github.com"}], target_repo="owner/demo", target_dir_real=str(target_dir), resolved_venv=venv, home=home, runners_dir=home / "code-mower-audit-runners"), (None, {}))
            other_venv, other_svc, ghe_root = _make_venv(home, "other-venv"), home / "other-runners/ext-svc", home / "ghe-runners"
            (ghe_sib := ghe_root / "ghe-demo").mkdir(parents=True); other_svc.mkdir(parents=True); (home / "Library/LaunchAgents").mkdir(parents=True, exist_ok=True)  # noqa: E702
            (other_svc / ".runner").write_text(json.dumps({"agentName": "ext-svc", "gitHubUrl": "https://github.com/owner/demo"}), encoding="utf-8"); (other_svc / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={venv / 'bin/python'}\nLANE_CODEX_EXTRA_FLAGS=--external\n", encoding="utf-8")  # noqa: E702
            (home / "Library/LaunchAgents/actions.runner.ext-svc.plist").write_bytes(plistlib.dumps({"Label": "actions.runner.ext-svc", "WorkingDirectory": str(other_svc)}))
            (ghe_sib / ".runner").write_text(json.dumps({"agentName": "ghe-demo", "gitHubUrl": "https://ghe.example.internal/owner/demo"}), encoding="utf-8"); (ghe_sib / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={venv / 'bin/python'}\nPATH={safe_path}\n", encoding="utf-8")  # noqa: E702
            dry_cases = [runners.run_runners_add(**kw, dry_run=True, home=home, env={"HOME": str(home)}, run=no_run) for kw in ({"repo": "owner/demo", "name": "isolated-new", "runners_dir": home / "isolated-runners", "venv_path": venv}, {"repo": "owner/demo", "name": "diff-venv-new", "venv_path": other_venv}, {"repo": "owner/demo", "name": "gh-com-new", "runners_dir": ghe_root, "venv_path": venv}, {"repo": "other-org/demo", "name": "diff-org-new"}, {"repo": "owner/other-repo", "name": "cross-repo-new"})]
            self.assertEqual(([r["synced_env_from"] for r in dry_cases], dry_cases[-1]["synced_env_keys"]), ([None, None, None, None, "b-healthy"], ["CLAUDE_AUDIT_MAX_BUDGET_USD", "CLAUDE_AUDIT_MAX_DIFF_BYTES", "CODEX_AUDIT_VENV_PATH", "PATH"]))
            if os.name == "posix":
                (local_bin := home / "ssh-home/.local/bin").mkdir(parents=True); (fake_cli := local_bin / "code-mower").write_text("#!/bin/sh\nprintf 'ARGS:%s|PATH:%s\\n' \"$*\" \"$PATH\"\n", encoding="utf-8"); os.chmod(fake_cli, 0o755)  # noqa: E702
                remote_cmd = runners._build_remote_ssh_command(["code-mower", "runners", "status", "--json", "--runners-dir", "~/my runners"])
                for base_path in ("/usr/bin:/bin", ""):
                    proc = subprocess.run(["/bin/sh", "-c", remote_cmd], shell=False, capture_output=True, text=True, check=False, env={"HOME": str(home / "ssh-home"), "PATH": base_path})
                    self.assertTrue(proc.returncode == 0 and "ARGS:runners status --json --runners-dir ~/my runners|" in proc.stdout and {str(local_bin), "/usr/bin", "/bin"}.issubset(p := proc.stdout.split("|PATH:", 1)[1].strip().split(":")) and "" not in p, proc.stderr)

    def test_upgrade_no_cache_dir_default_and_allow_cache_toggle(self) -> None:
        with TemporaryDirectory() as tmp:
            home, venv = Path(tmp), _make_venv(Path(tmp))
            fake_probe = lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", "")  # noqa: E731
            default_up = runners.upgrade_runner_venv(venv_path=venv, target="2.0.0", dry_run=True, home=home, env={"HOME": str(home)}, run=fake_probe)
            allow_up = runners.upgrade_runner_venv(venv_path=venv, target="2.0.0", dry_run=True, no_cache_dir=False, home=home, env={"HOME": str(home)}, run=fake_probe)
            self.assertEqual((default_up["no_cache_dir"], "--no-cache-dir" in default_up["command"], allow_up["no_cache_dir"], "--no-cache-dir" in allow_up["command"]), (True, True, False, False))
            ssh_cmds: list[str] = []
            ssh_run = lambda argv, **_kw: (ssh_cmds.append(argv[-1]), subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True, "action": "upgrade", "status": "dry_run"}), ""))[1]  # noqa: E731
            runners.upgrade_runner_venv(host="ops@mac-mini.local", target="2.0.0", dry_run=True, run=ssh_run)
            runners.upgrade_runner_venv(host="ops@mac-mini.local", target="2.0.0", dry_run=True, no_cache_dir=False, run=ssh_run)
            self.assertEqual(("--no-cache-dir" in ssh_cmds[0], "--allow-cache" in ssh_cmds[0], "--allow-cache" in ssh_cmds[1], "--no-cache-dir" in ssh_cmds[1]), (True, False, True, False))
            for flag, no_c in (("--no-cache-dir", True), ("--allow-cache", False)):
                with self.assertRaisesRegex(runners.RunnerError, f"does not support {flag}"):
                    runners.upgrade_runner_venv(host="ops@mac-mini.local", target="2.0.0", dry_run=True, no_cache_dir=no_c, run=lambda argv, _f=flag, **_kw: subprocess.CompletedProcess(argv, 2, "", f"error: unrecognized arguments: {_f}\n"))
            for extra_flags, expect_no_cache in (((), True), (("--no-cache-dir",), True), (("--allow-cache",), False), (("--allow-cache", "--no-cache-dir"), True)):
                with mock.patch.object(runners.subprocess, "run", side_effect=fake_probe), redirect_stdout(out := io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(runners.main(["upgrade", "--venv-path", str(venv), "--target", "2.0.0", "--dry-run", *extra_flags, "--json"]), 0)
                parsed = json.loads(out.getvalue())
                self.assertEqual((parsed["no_cache_dir"], "--no-cache-dir" in parsed["command"]), (expect_no_cache, expect_no_cache))

    def test_runners_smoke_timeout_cli(self) -> None:
        self.assertEqual(runners.DEFAULT_SMOKE_TIMEOUT, 60.0)
        for flags, expected in (([], 60.0), (["--timeout", "20"], 20.0)):
            with self.subTest(flags=flags), mock.patch.object(runners, "run_runners_smoke", return_value={"ok": True}) as smoke, redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["runners", "smoke", "--json", *flags]), 0)
                self.assertEqual(smoke.call_args.kwargs["timeout"], expected)

        with redirect_stdout(help_text := io.StringIO()), self.assertRaises(SystemExit) as exit_info:
            cli.main(["runners", "smoke", "--help"])
        self.assertEqual(exit_info.exception.code, 0)
        self.assertIn("timeout in seconds (default: 60)", " ".join(help_text.getvalue().split()))

    def test_runners_smoke_validation_ssh_isolation_cleanup_and_redaction(self) -> None:
        self.assertEqual((runners.validate_smoke_providers(None), runners.validate_smoke_providers("Codex, claude, codex"), runners.validate_smoke_timeout(15)), (["claude", "codex"], ["codex", "claude"], 15.0))
        for bad_p in ("", "unknown", "claude;id", "claude,gemini", []):
            self.assertRaises(runners.RunnerError, runners.validate_smoke_providers, bad_p)
        self.assertEqual(runners.MAX_SMOKE_TIMEOUT, 120.0)
        self.assertEqual(runners.validate_smoke_timeout(120), 120.0)
        for bad_t in (0, -5, True, False, float("nan"), float("inf"), runners.MAX_SMOKE_TIMEOUT + 1):
            self.assertRaises(runners.RunnerError, runners.validate_smoke_timeout, bad_t)
        # SSH forwarding uses allowlisted arguments only and preserves structured exit-1 JSON failures
        ssh_seen: list[tuple[list[str], bool, float | None]] = []
        ssh_ok = lambda argv, shell=True, timeout=None, **_kw: (ssh_seen.append((list(argv), shell, timeout)), subprocess.CompletedProcess(argv, 0, json.dumps({"schema_version": runners.SCHEMA_VERSION, "action": "smoke", "ok": True, "status": "ok", "venv_version": "2.0.0", "checks": [{"provider": "claude", "ok": True, "status": "ok", "detail": "ok", "duration_ms": 12}], "summary": {"total": 1, "passed": 1, "failed": 0, "by_status": {"ok": 1}}}), ""))[1]  # noqa: E731
        rem_ok = runners.run_runners_smoke(host="ops@mac-studio.local", runners_dir="~/runners", venv_path="~/venv", providers="claude", timeout=20, run=ssh_ok)
        self.assertEqual((rem_ok["ok"], rem_ok["host"], ssh_seen[0][1], ssh_seen[0][0][:7]), (True, "ops@mac-studio.local", False, ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", "ops@mac-studio.local"]))
        self.assertTrue("code-mower runners smoke --json --providers claude --timeout 20 --runners-dir '~/runners' --venv-path '~/venv'" in ssh_seen[0][0][7] and (ssh_seen[0][2] or 0) >= 90.0)
        ssh_fail = mock.Mock(return_value=subprocess.CompletedProcess([], 1, json.dumps({"schema_version": runners.SCHEMA_VERSION, "action": "smoke", "ok": False, "status": "failed", "venv_version": "2.0.0", "checks": [{"provider": "claude", "ok": False, "status": "auth_error", "detail": "claude authentication or keychain failure (exit 1)", "duration_ms": 5}], "summary": {"total": 1, "passed": 0, "failed": 1, "by_status": {"auth_error": 1}}}), ""))
        rem_fail = runners.run_runners_smoke(host="ops@mac-studio.local", providers="claude,codex", run=ssh_fail)
        self.assertEqual(shlex.split(ssh_fail.call_args.args[0][-1])[-4:], ["--providers", "claude,codex", "--timeout", "60"])
        self.assertEqual(ssh_fail.call_args.kwargs["timeout"], runners.SSH_TIMEOUT + runners.VERIFY_TIMEOUT + 2 * 60.0 + 30.0)
        self.assertEqual((rem_fail["ok"], rem_fail["host"], rem_fail["checks"][0]["status"]), (False, "ops@mac-studio.local", "auth_error"))
        for bad_remote in ({"action": "status", "ok": True}, {"action": "smoke", "ok": True}, {"action": "smoke", "ok": True, "status": "ok", "checks": [{"provider": "claude", "ok": True, "status": "ok"}]}, {"action": "smoke", "ok": True, "status": "ok", "checks": [{"provider": "claude", "ok": True, "status": "ok"}, {"provider": "codex", "ok": False, "status": "auth_error"}]}, {"action": "smoke", "ok": True, "status": "failed", "checks": [{"provider": "claude", "ok": True, "status": "ok"}, {"provider": "codex", "ok": True, "status": "ok"}]}, {"action": "smoke", "ok": True, "status": "ok", "checks": [{"provider": "claude", "ok": True, "status": "ok"}, {"provider": "codex", "ok": True, "status": "ok"}], "summary": {"total": 2, "passed": 1, "failed": 1}}, {"action": "smoke", "ok": False, "checks": [{"provider": "claude"}]}, {"action": "smoke", "ok": False, "checks": [], "summary": "bad"}, {"action": "smoke", "ok": False, "status": "failed", "error": "x", "checks": 123}):
            with self.assertRaises(runners.RunnerError):
                runners.run_runners_smoke(host="ops@mac-studio.local", providers="claude,codex", run=lambda argv, _p=bad_remote, **_kw: subprocess.CompletedProcess(argv, 0 if _p.get("ok") else 1, json.dumps(_p), ""))
        with TemporaryDirectory() as tmp:
            home, venv = Path(tmp), _make_venv(Path(tmp))
            (home / ".codex").mkdir(mode=0o700)
            (home / ".codex/auth.json").write_text('{"token":"codex-fixture-cred"}\n', encoding="utf-8")
            base_env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "GITHUB_TOKEN": "fixture-gh-token-1", "GH_TOKEN": "fixture-gh-token-2", "ANTHROPIC_API_KEY": "fixture-anthropic-val", "OPENAI_API_KEY": "fixture-openai-val", "CLAUDE_CONFIG_DIR": str(home / "alt-claude"), "CODEX_HOME": str(home / "alt-codex"), "UNRELATED_HOST_SECRET": "host-secret-val"}
            calls: list[dict[str, object]] = []
            seen_tmp_roots: list[Path] = []

            def fake_ok_run(argv, *, env=None, cwd=None, shell=True, stdin=None, **_kw):
                calls.append({"argv": list(argv), "env": dict(env or {}), "cwd": cwd, "shell": shell, "stdin": stdin, "timeout": _kw["timeout"]})
                if "--version" in argv and argv[0] != "codex":
                    return subprocess.CompletedProcess(argv, 0, "code-mower 2.0.0\n", "")
                if argv[0] == "claude":
                    tmp_root = Path(str((env or {}).get("TMPDIR", ""))).parent
                    seen_tmp_roots.append(tmp_root)
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"is_error": False, "result": "ok"}), "")
                if argv[:2] == ["codex", "--version"]:
                    tmp_root = Path(str((env or {}).get("TMPDIR", ""))).parent
                    seen_tmp_roots.append(tmp_root)
                    copied = Path(str((env or {}).get("HOME", ""))) / ".codex/auth.json"
                    self.assertTrue(copied.is_file() and (stat.S_IMODE(copied.lstat().st_mode) == 0o400 if os.name == "posix" else True))
                    return subprocess.CompletedProcess(argv, 0, "codex-cli 0.169.0\n", "")
                if argv[:2] == ["codex", "exec"]:
                    return subprocess.CompletedProcess(argv, 0, "ok\n", "")
                raise AssertionError(f"unexpected argv: {argv}")

            with mock.patch("code_mower.claude_cli_environment.sys.platform", "darwin"):
                rep = runners.run_runners_smoke(home=home, env=base_env, run=fake_ok_run)
            by_p = {c["provider"]: c for c in rep["checks"]}
            self.assertEqual((rep["ok"], rep["status"], rep["venv_path"], rep["venv_version"], rep["summary"], by_p["claude"]["status"], by_p["claude"]["isolated_home"], by_p["codex"]["status"], by_p["codex"]["version"], by_p["codex"]["isolated_home"]), (True, "ok", str(venv), "2.0.0", {"total": 2, "passed": 2, "failed": 0, "by_status": {"ok": 2}}, "ok", "macos_keychain_fallback", "ok", "0.169.0", "ephemeral"))
            claude_call = next(c for c in calls if c["argv"][0] == "claude")
            self.assertEqual(claude_call["timeout"], 60.0)
            self.assertEqual(next(c["timeout"] for c in calls if c["argv"] == ["codex", "--version"]), 10.0)
            codex_call = next(c for c in calls if c["argv"][:2] == ["codex", "exec"])
            self.assertEqual((claude_call["shell"], claude_call["stdin"], claude_call["env"]["CLAUDE_CODE_SAFE_MODE"], claude_call["env"]["HOME"], "--max-budget-usd" in claude_call["argv"], "0.05" in claude_call["argv"]), (False, subprocess.DEVNULL, "1", str(home), True, True))
            for stripped in ("GITHUB_TOKEN", "GH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CONFIG_DIR", "OPENAI_API_KEY", "UNRELATED_HOST_SECRET"):
                self.assertNotIn(stripped, claude_call["env"])
            self.assertEqual((codex_call["shell"], codex_call["stdin"], codex_call["cwd"], codex_call["env"]["HOME"] != str(home), "--sandbox" in codex_call["argv"], "--skip-git-repo-check" in codex_call["argv"]), (False, subprocess.DEVNULL, codex_call["env"]["TMPDIR"], True, True, True))
            for stripped in ("GITHUB_TOKEN", "GH_TOKEN", "CODEX_HOME", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "UNRELATED_HOST_SECRET"):
                self.assertNotIn(stripped, codex_call["env"])
            # All ephemeral temp directories are cleaned up after smoke finishes
            self.assertTrue(len(seen_tmp_roots) == 2 and all(not p.exists() for p in seen_tmp_roots))
            txt = runners.render_runners_text(rep)
            self.assertTrue("Status: ok (2/2 passed)" in txt and "claude: ok" in txt and "codex: ok" in txt)
            for secret in ("fixture-gh-token-1", "fixture-gh-token-2", "fixture-anthropic-val", "codex-fixture-cred"):
                self.assertNotIn(secret, json.dumps(rep) + txt)
            # When configured Code Mower runners exist, smoke probes each runner's service .path/.env/systemd env (validating PATH) instead of inheriting SSH shell tokens/PATH
            runner_bin, sd_bin, world_bin = home / "runner-bin", home / "sd-bin", home / "world-bin"
            for d, mode in ((runner_bin, 0o755), (sd_bin, 0o755), (world_bin, 0o777)): d.mkdir(); os.chmod(d, mode)  # noqa: E701, E702
            svc_r1 = home / "code-mower-audit-runners/svc-r1"
            svc_r1.mkdir(parents=True)
            (svc_r1 / ".runner").write_text(json.dumps({"agentName": "svc-r1"}), encoding="utf-8")
            (svc_r1 / ".path").write_text(f"{runner_bin}:/usr/bin:/bin\n", encoding="utf-8")
            os.chmod(svc_r1 / ".path", 0o600)
            (svc_r1 / ".env").write_text(f"USER=runner\nLOGNAME=runner\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={venv / 'bin/python'}\nOPENAI_API_KEY=runner-svc-openai-val\n", encoding="utf-8")
            os.chmod(svc_r1 / ".env", 0o600)
            svc_calls: list[dict[str, object]] = []

            def _svc_run(argv, *, env=None, **_kw):
                svc_calls.append({"argv": list(argv), "env": dict(env or {})})
                return fake_ok_run(argv, env=env, **_kw)

            ssh_shell_env = {**base_env, "PATH": "/ssh-only-bin:/usr/bin:/bin", "CLAUDE_CODE_OAUTH_TOKEN": "ssh-shell-claude-val", "OPENAI_API_KEY": "ssh-shell-openai-val"}
            svc_rep = runners.run_runners_smoke(home=home, env=ssh_shell_env, run=_svc_run)
            svc_claude = next(c for c in svc_calls if c["argv"][0] == "claude")
            svc_codex = next(c for c in svc_calls if c["argv"][:2] == ["codex", "exec"])
            exp_r_path = os.pathsep.join(dict.fromkeys(os.path.realpath(p) for p in (str(runner_bin), "/usr/bin", "/bin")))
            self.assertEqual((svc_rep["ok"], svc_rep["env_source"], svc_rep["checks"][0]["runners"], svc_claude["env"]["PATH"], "CLAUDE_CODE_OAUTH_TOKEN" in svc_claude["env"], svc_codex["env"]["PATH"], svc_codex["env"].get("OPENAI_API_KEY"), "[svc-r1]" in runners.render_runners_text(svc_rep)), (True, "runner_env", ["svc-r1"], exp_r_path, False, exp_r_path, "runner-svc-openai-val", True))
            (svc_r1 / ".path").unlink()
            # Systemd EnvironmentFile= overrides Environment= per systemd.exec(5); .d/*.conf drop-ins and conflicting runner envs fail closed
            (sd_dir := home / ".config/systemd/user").mkdir(parents=True, exist_ok=True)
            (sd_ef := home / "runner-sd.env").write_text("OPENAI_API_KEY=from-env-file\n", encoding="utf-8"); os.chmod(sd_ef, 0o600)  # noqa: E702
            (sd_unit := sd_dir / "actions.runner.svc-r1.service").write_text(f'[Service]\nWorkingDirectory={svc_r1}\nEnvironmentFile={sd_ef}\nEnvironment="PATH={sd_bin}:/usr/bin:/bin" OPENAI_API_KEY=sd-unit-val\n', encoding="utf-8")
            (svc_r1 / ".env").write_text(f"USER=runner\nLOGNAME=runner\nSHELL=/bin/bash\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={venv / 'bin/python'}\n", encoding="utf-8"); os.chmod(svc_r1 / ".env", 0o600)  # noqa: E702
            svc_calls.clear()
            sd_rep = runners.run_runners_smoke(home=home, env=ssh_shell_env, providers="codex", run=_svc_run)
            sd_codex = next(c for c in svc_calls if c["argv"][:2] == ["codex", "exec"])
            exp_sd_path = os.pathsep.join(dict.fromkeys(os.path.realpath(p) for p in (str(sd_bin), "/usr/bin", "/bin")))
            self.assertEqual((sd_rep["ok"], sd_codex["env"]["PATH"], sd_codex["env"].get("OPENAI_API_KEY")), (True, exp_sd_path, "from-env-file"))
            (sd_dropin := Path(f"{sd_unit}.d")).mkdir(); (sd_dropin / "override.conf").write_text("[Service]\nEnvironment=OPENAI_API_KEY=dropin\n", encoding="utf-8")  # noqa: E702
            dropin_rep = runners.run_runners_smoke(home=home, env=ssh_shell_env, providers="codex", run=_svc_run)
            self.assertEqual((dropin_rep["ok"], dropin_rep["checks"][0]["status"], "drop-in overrides" in dropin_rep["checks"][0]["detail"]), (False, "error", True))
            (sd_dropin / "override.conf").unlink(); sd_dropin.rmdir()  # noqa: E702
            sd_unit.write_text(f"[Service]\nWorkingDirectory={svc_r1}\nEnvironmentFile=-{home}/*.env\n", encoding="utf-8")
            glob_rep = runners.run_runners_smoke(home=home, env=ssh_shell_env, providers="codex", run=_svc_run)
            sd_unit.write_text(f"[Service]\nWorkingDirectory={svc_r1}\nEnvironment=HOME=%h\n", encoding="utf-8")
            spec_rep = runners.run_runners_smoke(home=home, env=ssh_shell_env, providers="codex", run=_svc_run)
            sd_unit.write_text("[Service]\nWorkingDirectory=%h/code-mower-audit-runners/svc-r1\n", encoding="utf-8")
            wd_spec_rep = runners.run_runners_smoke(home=home, env=ssh_shell_env, providers="codex", run=_svc_run)
            sd_unit.write_bytes(b"\xff\xfe[Service]\n")
            bad_sd_rep = runners.run_runners_smoke(home=home, env=ssh_shell_env, providers="codex", run=_svc_run)
            self.assertEqual((glob_rep["ok"], "literal absolute path" in glob_rep["checks"][0]["detail"], spec_rep["ok"], "specifiers" in spec_rep["checks"][0]["detail"], wd_spec_rep["ok"], bad_sd_rep["ok"], "runner service discovery failed" in bad_sd_rep["checks"][0]["detail"]), (False, True, False, True, False, False, True))
            sd_unit.unlink()
            (svc_r2 := home / "code-mower-audit-runners/svc-r2").mkdir(parents=True)
            (svc_r2 / ".runner").write_text(json.dumps({"agentName": "svc-r2"}), encoding="utf-8")
            (svc_r2 / ".env").write_text(f"USER=runner\nLOGNAME=runner\nSHELL=/bin/bash\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={venv / 'bin/python'}\nOPENAI_API_KEY=other-runner-val\n", encoding="utf-8"); os.chmod(svc_r2 / ".env", 0o600)  # noqa: E702
            conflict_rep, claude_only_rep = runners.run_runners_smoke(home=home, env=ssh_shell_env, providers="codex", run=_svc_run), runners.run_runners_smoke(home=home, env=ssh_shell_env, providers="claude", run=_svc_run)
            self.assertEqual((conflict_rep["ok"], "conflicting runner service environments" in conflict_rep["checks"][0]["detail"], claude_only_rep["ok"]), (False, True, True))
            (svc_r2 / ".runner").unlink(); (svc_r2 / ".env").unlink()  # noqa: E702
            # Malformed LaunchAgent plist fails closed rather than silently falling back
            (la_dir := home / "Library/LaunchAgents").mkdir(parents=True, exist_ok=True)
            (bad_pl := la_dir / "actions.runner.bad.plist").write_text("<plist><broken", encoding="utf-8")
            pl_rep = runners.run_runners_smoke(home=home, env=ssh_shell_env, providers="claude", run=_svc_run)
            self.assertEqual((pl_rep["ok"], "runner service discovery failed" in pl_rep["checks"][0]["detail"]), (False, True))
            bad_pl.unlink()
            if os.name == "posix":
                (svc_r1 / ".env").write_text(f"PATH={world_bin}:/usr/bin:/bin\n", encoding="utf-8"); os.chmod(svc_r1 / ".env", 0o600)  # noqa: E702
                bad_path = runners.run_runners_smoke(home=home, env=ssh_shell_env, providers="claude", run=_svc_run)
                self.assertEqual((bad_path["ok"], bad_path["checks"][0]["status"], "unsafe PATH" in bad_path["checks"][0]["detail"]), (False, "error", True))
                untrusted_venv = _make_venv(home, "untrusted-venv")
                (svc_r1 / ".env").write_text(f"CODE_MOWER_PYTHON={untrusted_venv / 'bin/python'}\n", encoding="utf-8"); os.chmod(svc_r1 / ".env", 0o660)  # noqa: E702
                svc_calls.clear()
                bad_svc = runners.run_runners_smoke(home=home, env=ssh_shell_env, providers="claude", run=_svc_run)
                self.assertEqual((bad_svc["ok"], bad_svc["checks"][0]["status"], "private regular file" in bad_svc["checks"][0]["detail"], any(str(untrusted_venv) in str(c["argv"][0]) for c in svc_calls)), (False, "error", True, False))
                os.chmod(svc_r1 / ".env", 0o600)
            (svc_r1 / ".runner").unlink(); (svc_r1 / ".env").unlink()  # noqa: E702
            # Linux/non-darwin uses pure ephemeral HOME for claude
            with mock.patch("code_mower.claude_cli_environment.sys.platform", "linux"):
                lin_rep = runners.run_runners_smoke(home=home, env=base_env, providers="claude", run=fake_ok_run)
            self.assertEqual((lin_rep["ok"], lin_rep["checks"][0]["isolated_home"]), (True, "ephemeral"))
            # Failure classifications (auth_error, binary_missing, timeout, sentinel error) + secret redaction + cleanup
            fail_roots: list[Path] = []
            secret_leak = "fixture-leaked-sentinel-999"

            def _make_fail_run(mode: str):
                def _run(argv, *, env=None, **_kw):
                    if "--version" in argv and argv[0] != "codex":
                        return subprocess.CompletedProcess(argv, 0, "code-mower 2.0.0\n", "")
                    if env and env.get("TMPDIR"):
                        fail_roots.append(Path(env["TMPDIR"]).parent)
                    if mode == "auth_json" and argv[0] == "claude":
                        return subprocess.CompletedProcess(argv, 1, json.dumps({"is_error": True, "api_error_status": 401, "result": f"Unauthorized {secret_leak}"}), "")
                    if mode == "auth_keychain" and argv[0] == "claude":
                        return subprocess.CompletedProcess(argv, 1, "", f"SecKeychainSearchCopyNext failed: {secret_leak}")
                    if mode == "auth_codex" and argv[:2] == ["codex", "exec"]:
                        return subprocess.CompletedProcess(argv, 1, "", f"HTTP 401 Unauthorized: Bearer {secret_leak}")
                    if mode == "missing":
                        raise FileNotFoundError(2, "No such file", argv[0])
                    if mode == "timeout":
                        raise subprocess.TimeoutExpired(argv, 5)
                    if mode == "bad_sentinel" and argv[0] == "claude":
                        return subprocess.CompletedProcess(argv, 0, json.dumps({"is_error": False, "result": f"nope {secret_leak}"}), "")
                    if mode == "bad_sentinel" and argv[:2] == ["codex", "exec"]:
                        return subprocess.CompletedProcess(argv, 0, f"unexpected {secret_leak}\n", "")
                    return subprocess.CompletedProcess(argv, 0, "codex-cli 0.169.0\n", "")
                return _run

            for mode, prov, exp_status in (("auth_json", "claude", "auth_error"), ("auth_keychain", "claude", "auth_error"), ("auth_codex", "codex", "auth_error"), ("missing", "claude", "binary_missing"), ("missing", "codex", "binary_missing"), ("timeout", "claude", "timeout"), ("timeout", "codex", "timeout"), ("bad_sentinel", "claude", "error"), ("bad_sentinel", "codex", "error")):
                f_rep = runners.run_runners_smoke(home=home, env=base_env, providers=prov, timeout=5, run=_make_fail_run(mode))
                blob = json.dumps(f_rep) + runners.render_runners_text(f_rep)
                self.assertEqual((f_rep["ok"], f_rep["checks"][0]["status"], secret_leak in blob), (False, exp_status, False), f"mode={mode} prov={prov}")
            self.assertTrue(fail_roots and all(not p.exists() for p in fail_roots))
            # Codex --version reports its 10s cap within the default 60s provider budget.
            ver_to = runners.run_runners_smoke(home=home, env=base_env, providers="codex", run=_make_fail_run("timeout"))
            self.assertEqual((ver_to["ok"], ver_to["checks"][0]["status"], "10s" in ver_to["checks"][0]["detail"]), (False, "timeout", True))
            # Ephemeral credential cleanup failure fails closed (never silently reports ok) and cleans up inside tmp
            orig_mkdtemp = runners.tempfile.mkdtemp
            with mock.patch.object(runners.tempfile, "mkdtemp", side_effect=lambda *a, **kw: orig_mkdtemp(*a, dir=str(home), **kw)), mock.patch.object(fleet_exec, "cleanup_ephemeral_audit_home", side_effect=OSError("busy")):
                c_ok = runners.run_runners_smoke(home=home, env=base_env, providers="claude", run=fake_ok_run)
                c_bad = runners.run_runners_smoke(home=home, env=base_env, providers="claude", run=_make_fail_run("auth_json"))
            self.assertEqual((c_ok["ok"], c_ok["checks"][0]["status"], "cleanup failed" in c_ok["checks"][0]["detail"], c_bad["ok"], c_bad["checks"][0].get("cleanup_failed")), (False, "error", True, False, True))
            # Timeout kills entire child process group on POSIX (verified via kernel-released flock, independent of orphan reaping)
            if os.name == "posix":
                import fcntl
                lock_file, ready_file = home / "gc.lock", home / "gc.ready"
                gc_py = f"import fcntl,pathlib,time; f=open({str(lock_file)!r},'w'); fcntl.flock(f,fcntl.LOCK_EX); pathlib.Path({str(ready_file)!r}).write_text('1'); time.sleep(30)"
                with self.assertRaises(subprocess.TimeoutExpired):
                    runners._run_isolated_subprocess(["/bin/sh", "-c", f"{shlex.quote(runners.sys.executable)} -c {shlex.quote(gc_py)} & wait"], timeout=0.5, env={"PATH": "/usr/bin:/bin"}, cwd=str(home))
                self.assertTrue(ready_file.is_file())
                with open(lock_file, "r+", encoding="utf-8") as lfh:
                    for _ in range(40):
                        try: fcntl.flock(lfh, fcntl.LOCK_EX | fcntl.LOCK_NB); break  # noqa: E701, E702
                        except BlockingIOError: runners.time.sleep(0.025)  # noqa: E701
                    else:
                        self.fail("grandchild kept flock after process-group SIGKILL")
                    fcntl.flock(lfh, fcntl.LOCK_UN)
            # CLI dispatch returns 0 on pass and 1 on failure
            with mock.patch.object(runners.subprocess, "run", side_effect=fake_ok_run), mock.patch.dict(os.environ, base_env, clear=False), redirect_stdout(out_ok := io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["runners", "smoke", "--providers", "claude,codex", "--json"]), 0)
            self.assertTrue(json.loads(out_ok.getvalue())["ok"])
            with mock.patch.object(runners.subprocess, "run", side_effect=_make_fail_run("auth_json")), mock.patch.dict(os.environ, base_env, clear=False), redirect_stdout(out_bad := io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["runners", "smoke", "--providers", "claude", "--json"]), 1)
            self.assertEqual(json.loads(out_bad.getvalue())["checks"][0]["status"], "auth_error")

    def test_sync_env_dry_run_apply_idempotent_ssh_and_cli(self) -> None:
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            shared_env = home / ".config/code-mower/runner-shared.env"
            shared_env.parent.mkdir(parents=True)
            tok_claude, tok_openai = "fixture-claude-oauth-secret-999", "fixture-openai-secret-888"
            shared_env.write_text(f'# Shared secrets\n\nCLAUDE_CODE_OAUTH_TOKEN="{tok_claude}"\nCLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT=\'2027-06-15T12:00:00Z\'\nOPENAI_API_KEY={tok_openai}\nBASE64_PAD=abc==\n', encoding="utf-8")
            os.chmod(shared_env, 0o600)
            r1, r2, other = home / "code-mower-audit-runners/r-alpha", home / "code-mower-audit-runners/r-beta", home / "actions-runner"
            for d in (r1, r2, other): d.mkdir(parents=True)  # noqa: E701
            (r1 / ".runner").write_text(json.dumps({"agentName": "alpha"}), encoding="utf-8")
            (r1 / ".env").write_text("# keep comment\nUSER=runner\nCODE_MOWER_PYTHON=/venv/bin/python\nCLAUDE_CODE_OAUTH_TOKEN=old-secret-111\nOPENAI_API_KEY=old-openai-222\nOPENAI_API_KEY=old-openai-dup\n", encoding="utf-8")
            os.chmod(r1 / ".env", 0o644)
            (r2 / ".runner").write_text(json.dumps({"agentName": "beta"}), encoding="utf-8")
            (other / ".runner").write_text(json.dumps({"agentName": "generic-ci"}), encoding="utf-8")
            (other / ".env").write_text("UNRELATED=keep\n", encoding="utf-8")
            before_r1 = (r1 / ".env").read_text(encoding="utf-8")
            # Unconfigured directory inside runners_dir (only .env or config.sh, no .runner/.credentials) is NOT synced
            (unconf := home / "code-mower-audit-runners/r-unconf").mkdir(parents=True)
            (unconf / ".env").write_text("KEEP_ONLY=1\n", encoding="utf-8")
            # Default is dry-run: previews changes without touching disk and never leaks secret values
            dry = runners.run_runners_sync_env(home=home, env={"HOME": str(home)})
            dry_blob = json.dumps(dry) + runners.render_runners_text(dry)
            by_r = {r["name"]: r for r in dry["runners"]}
            self.assertEqual((dry["ok"], dry["dry_run"], dry["status"], dry["runner_count"], dry["would_update"], dry["updated"]), (True, True, "dry_run", 2, ["alpha", "beta"], []))
            self.assertEqual((by_r["alpha"]["added_keys"], by_r["alpha"]["updated_keys"], by_r["alpha"]["unchanged_keys"], by_r["alpha"]["mode_fixed"]), (["BASE64_PAD", "CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT"], ["CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY"], [], os.name == "posix"))
            self.assertEqual((by_r["beta"]["added_keys"], (r1 / ".env").read_text(encoding="utf-8"), (r2 / ".env").exists()), (["BASE64_PAD", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT", "OPENAI_API_KEY"], before_r1, False))
            for secret in (tok_claude, tok_openai, "old-secret-111", "old-openai-222", "old-openai-dup", "abc=="): self.assertNotIn(secret, dry_blob)  # noqa: E701
            # Apply writes atomically with mode 0600, preserves runner-specific keys/comments, and leaves generic runner untouched
            applied = runners.run_runners_sync_env(dry_run=False, home=home, env={"HOME": str(home)})
            app_blob = json.dumps(applied) + runners.render_runners_text(applied)
            self.assertEqual((applied["ok"], applied["dry_run"], applied["status"], applied["updated"], applied["would_update"]), (True, False, "updated", ["alpha", "beta"], []))
            for secret in (tok_claude, tok_openai, "old-secret-111", "abc=="): self.assertNotIn(secret, app_blob)  # noqa: E701
            self.assertEqual((r1 / ".env").read_text(encoding="utf-8").splitlines(), ["# keep comment", "USER=runner", "CODE_MOWER_PYTHON=/venv/bin/python", "BASE64_PAD=abc==", f"CLAUDE_CODE_OAUTH_TOKEN={tok_claude}", "CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT=2027-06-15T12:00:00Z", f"OPENAI_API_KEY={tok_openai}"])
            self.assertEqual((r2 / ".env").read_text(encoding="utf-8").splitlines(), ["BASE64_PAD=abc==", f"CLAUDE_CODE_OAUTH_TOKEN={tok_claude}", "CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT=2027-06-15T12:00:00Z", f"OPENAI_API_KEY={tok_openai}"])
            self.assertEqual(((other / ".env").read_text(encoding="utf-8"), (unconf / ".env").read_text(encoding="utf-8")), ("UNRELATED=keep\n", "KEEP_ONLY=1\n"))
            if os.name == "posix": self.assertEqual((stat.S_IMODE(os.lstat(r1 / ".env").st_mode), stat.S_IMODE(os.lstat(r2 / ".env").st_mode)), (0o600, 0o600))  # noqa: E701
            # Second apply is completely idempotent; explicit --runners-dir scopes strictly to that directory
            again = runners.run_runners_sync_env(dry_run=False, home=home, env={"HOME": str(home)})
            self.assertEqual((again["ok"], again["status"], again["updated"], again["unchanged"]), (True, "up_to_date", [], ["alpha", "beta"]))
            (la_dir := home / "Library/LaunchAgents").mkdir(parents=True)
            (la_dir / "actions.runner.alpha.plist").write_bytes(plistlib.dumps({"Label": "actions.runner.alpha", "WorkingDirectory": str(r1)}))
            alt_r = home / "alt-runners/r-alt"
            alt_r.mkdir(parents=True)
            (alt_r / ".runner").write_text(json.dumps({"agentName": "alt"}), encoding="utf-8")
            self.assertEqual([r["name"] for r in runners.run_runners_sync_env(runners_dir=alt_r.parent, dry_run=True, home=home, env={"HOME": str(home)})["runners"]], ["alt"])
            # SSH --host forwarding, validation, remote payload verification, and CLI dispatch
            ssh_seen: list[tuple[list[str], bool]] = []
            valid_rem = {"ok": True, "action": "sync-env", "dry_run": False, "status": "updated", "runner_count": 1, "source": "/remote/with spaces/USER:SECRET", "source_keys": ["OPENAI_API_KEY"], "runners": [{"name": "r1", "needs_update": True, "updated": True, "added_keys": ["OPENAI_API_KEY"], "updated_keys": [], "unchanged_keys": [], "extra_secret": "drop-me"}], "updated": ["r1"], "would_update": [], "extra_top": "drop-top"}
            fake_ssh = lambda argv, shell=True, **_kw: (ssh_seen.append((list(argv), shell)), subprocess.CompletedProcess(argv, 0, json.dumps(valid_rem), ""))[1]  # noqa: E731
            rem = runners.run_runners_sync_env(host="ops@mac-mini.local", source="~/s.env", runners_dir="~/r", dry_run=False, run=fake_ssh)
            self.assertEqual((rem["host"], rem["source"], ssh_seen[0][1], "code-mower runners sync-env --apply --json --source" in ssh_seen[0][0][7], "--runners-dir" in ssh_seen[0][0][7], any(s in json.dumps(rem) for s in ("drop-me", "drop-top", "USER:SECRET"))), ("ops@mac-mini.local", "~/s.env", False, True, True, False))
            self.assertRaises(runners.RunnerError, runners.run_runners_sync_env, host="-oProxyCommand=id", run=fake_ssh)
            bad_r = valid_rem["runners"][0]
            for bad_rem in ({"ok": True, "action": "status"}, {**valid_rem, "dry_run": True}, {**valid_rem, "would_update": ["r1"]}, {**valid_rem, "runner_count": 2}, {**valid_rem, "status": "up_to_date"}, {**valid_rem, "errors": ["partial failure"]}, {**valid_rem, "errors": "bad"}, {**valid_rem, "source_keys": ["BAD=SECRET"]}, {**valid_rem, "source_keys": []}, {**valid_rem, "source_keys": ["OPENAI_API_KEY", "OPENAI_API_KEY"], "source_key_count": 2}, {**valid_rem, "source_key_count": 2}, {k: v for k, v in valid_rem.items() if k != "source_keys"}, {**valid_rem, "runners": [{**bad_r, "name": "Bearer secret"}], "updated": ["Bearer secret"]}, {**valid_rem, "runners": [{**bad_r, "name": "dir/sub"}], "updated": ["dir/sub"]}, {**valid_rem, "runners": [{**bad_r, "updated": False}]}, {**valid_rem, "runners": [{**bad_r, "added_keys": ["BAD=LEAK"]}]}, {**valid_rem, "runners": [{**bad_r, "updated_keys": ["OPENAI_API_KEY"]}]}, {**valid_rem, "runners": [{**bad_r, "added_keys": [], "unchanged_keys": []}]}, {**valid_rem, "runners": [{**bad_r, "needs_update": False, "updated": False}], "status": "up_to_date", "updated": []}, {**valid_rem, "runners": [{**bad_r, "updated_keys": "not-list"}]}, {**valid_rem, "runners": ["bad"]}, {"ok": False, "action": "sync-env", "error": "boom", "errors": "not-list"}):
                self.assertRaises(runners.RunnerError, runners.run_runners_sync_env, host="ops@mac-mini.local", dry_run=False, run=lambda argv, _r=bad_rem, **_kw: subprocess.CompletedProcess(argv, 0, json.dumps(_r), ""))
            rem_err = runners.run_runners_sync_env(host="ops@mac-mini.local", run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 1, json.dumps({"ok": False, "action": "sync-env", "error": "\x1b[31mbad\nOPENAI_API_KEY=\"rem secret\"", "errors": ["line\rBearer leak-2 --token tok-3", "user:colon-pass"]}), ""))
            self.assertEqual((rem_err["ok"], rem_err["error"], rem_err["errors"], any(s in json.dumps(rem_err) for s in ("rem secret", "leak-2", "tok-3", "colon-pass", "\x1b", "\n")), runners._sanitize_remote_error("permission denied")), (False, runners._REMOTE_REDACTED_MSG, [runners._REMOTE_REDACTED_MSG, runners._REMOTE_REDACTED_MSG], False, "permission denied"))
            with self.assertRaises(runners.RunnerError) as ssh_err_ctx:
                runners.run_runners_sync_env(host="ops@mac-mini.local", run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 255, "", "fatal: Basic raw-basic-secret\n"))
            self.assertEqual((str(ssh_err_ctx.exception), ssh_err_ctx.exception.__cause__, ssh_err_ctx.exception.__suppress_context__, "raw-basic-secret" in str(ssh_err_ctx.exception)), (runners._REMOTE_REDACTED_MSG, None, True, False))
            self.assertFalse(any(s in runners.render_runners_text({**valid_rem, "source": "USER:PASS", "runners": [{**bad_r, "name": "TOK=1", "added_keys": ["BAD=LEAK"]}]}) for s in ("BAD=LEAK", "USER:PASS", "TOK=1")))
            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False), redirect_stdout(out_d := io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["runners", "sync-env", "--runners-dir", str(alt_r.parent), "--json"]), 0)
            self.assertEqual((json.loads(out_d.getvalue())["dry_run"], (alt_r / ".env").exists()), (True, False))
            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False), redirect_stdout(out_a := io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["runners", "sync-env", "--runners-dir", str(alt_r.parent), "--apply", "--json"]), 0)
            self.assertEqual((json.loads(out_a.getvalue())["updated"], (alt_r / ".env").is_file()), (["alt"], True))
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                cli.main(["runners", "sync-env", "--dry-run", "--apply"])
            self.assertEqual(cm.exception.code, 2)

    def test_sync_env_fail_closed_security_and_strict_parsing(self) -> None:
        with TemporaryDirectory() as tmp:
            home, src = Path(tmp), Path(tmp) / "shared.env"
            r_dir = home / "code-mower-audit-runners/r1"
            r_dir.mkdir(parents=True)
            (r_dir / ".runner").write_text(json.dumps({"agentName": "r1"}), encoding="utf-8")
            with self.assertRaisesRegex(runners.RunnerError, "not found"):
                runners.run_runners_sync_env(source=src, home=home, env={"HOME": str(home)})
            (real_src := home / "real.env").write_text("KEY_A=val\n", encoding="utf-8"); os.chmod(real_src, 0o600)  # noqa: E702
            src.symlink_to(real_src)
            with self.assertRaisesRegex(runners.RunnerError, "symlink"):
                runners.run_runners_sync_env(source=src, home=home, env={"HOME": str(home)})
            src.unlink()
            if os.name == "posix":
                src.write_text("KEY_A=val\n", encoding="utf-8")
                for bad_mode in (0o644, 0o640, 0o604, 0o660, 0o700):
                    os.chmod(src, bad_mode)
                    with self.assertRaisesRegex(runners.RunnerError, "chmod 600"):
                        runners.run_runners_sync_env(source=src, home=home, env={"HOME": str(home)})
                os.chmod(src, 0o400)
                self.assertTrue(runners.run_runners_sync_env(source=src, home=home, env={"HOME": str(home)})["ok"])
                os.chmod(src, 0o600)
            leak = "super-secret-leak-sentinel-777"
            for bad_payload in (b"# only comment\n\n", f"MISSING_{leak}\n".encode(), f"lower_key={leak}\n".encode(), f"bad-tok-{leak}==\n".encode(), f"DUP={leak}\nDUP=2\n".encode(), f"CR={leak}\r\n".encode(), f"NUL={leak}\x00\n".encode(), f"UNI={leak}\u2028x\n".encode(), f'U1="{leak}\n'.encode(), f'U2={leak}"\n'.encode(), f'U3="{leak}" "x"\n'.encode(), f'U4="{leak}\\"x"\n'.encode(), b"\xff\xfeBAD=1\n"):
                src.write_bytes(bad_payload); os.chmod(src, 0o600)  # noqa: E702
                with self.assertRaises(runners.RunnerError) as exc_ctx:
                    runners.run_runners_sync_env(source=src, home=home, env={"HOME": str(home)})
                self.assertNotIn(leak, str(exc_ctx.exception))
            src.write_text("KEY_A=new-val\n", encoding="utf-8"); os.chmod(src, 0o600)  # noqa: E702
            # Symlinked .env fails closed BEFORE writing any sibling runner; symlinked runner dir & runners_dir also fail closed
            (r2 := home / "code-mower-audit-runners/r2").mkdir(parents=True)
            (r2 / ".runner").write_text(json.dumps({"agentName": "r2"}), encoding="utf-8")
            (r_dir / ".env").write_text("USER=u\n", encoding="utf-8"); os.chmod(r_dir / ".env", 0o600)  # noqa: E702
            (outside := home / "outside.env").write_text("OUTSIDE=1\n", encoding="utf-8")
            (r2 / ".env").symlink_to(outside)
            with self.assertRaisesRegex(runners.RunnerError, "symlink"):
                runners.run_runners_sync_env(source=src, dry_run=False, home=home, env={"HOME": str(home)})
            self.assertEqual((r_dir / ".env").read_text(encoding="utf-8"), "USER=u\n")
            (r2 / ".env").unlink()
            (sym_t := home / "sym-target").mkdir(); (sym_t / ".runner").write_text(json.dumps({"agentName": "sym"}), encoding="utf-8")  # noqa: E702
            (home / "code-mower-audit-runners/r-sym").symlink_to(sym_t)
            with self.assertRaisesRegex(runners.RunnerError, "symlink"):
                runners.run_runners_sync_env(source=src, dry_run=False, home=home, env={"HOME": str(home)})
            (home / "code-mower-audit-runners/r-sym").unlink()
            (home / "runners-link").symlink_to(home / "code-mower-audit-runners")
            with self.assertRaisesRegex(runners.RunnerError, "symlink"):
                runners.run_runners_sync_env(source=src, runners_dir=home / "runners-link", home=home, env={"HOME": str(home)})
            # Group-writable runner dir / .env, discovery errors, oversized merged .env, and read OSError all fail closed as RunnerError
            if os.name == "posix":
                os.chmod(r_dir / ".env", 0o660)
                with self.assertRaisesRegex(runners.RunnerError, "group/world-writable"):
                    runners.run_runners_sync_env(source=src, home=home, env={"HOME": str(home)})
                os.chmod(r_dir / ".env", 0o600); os.chmod(r_dir, 0o775)  # noqa: E702
                with self.assertRaisesRegex(runners.RunnerError, "group/world-writable"):
                    runners.run_runners_sync_env(source=src, home=home, env={"HOME": str(home)})
                os.chmod(r_dir, 0o755)
            # Service-discovered runners outside runners_dir (systemd/launchd overrides) are NEVER synced; concurrent .env edits fail closed
            (ext_r := home / "external-systemd-runner").mkdir()
            (ext_r / ".runner").write_text(json.dumps({"agentName": "ext"}), encoding="utf-8")
            (ext_r / ".env").write_text("KEEP_EXT=1\n", encoding="utf-8")
            (sd_dir := home / ".config/systemd/user").mkdir(parents=True)
            (sd_dir / "actions.runner.ext.service").write_text(f"[Service]\nWorkingDirectory={ext_r}\n", encoding="utf-8")
            (sd_drop := Path(f"{sd_dir / 'actions.runner.ext.service'}.d")).mkdir()
            (sd_drop / "override.conf").write_text(f"[Service]\nWorkingDirectory={ext_r}\n", encoding="utf-8")
            self.assertNotIn("ext", [r["name"] for r in runners.run_runners_sync_env(source=src, dry_run=False, home=home, env={"HOME": str(home)})["runners"]])
            self.assertEqual((ext_r / ".env").read_text(encoding="utf-8"), "KEEP_EXT=1\n")
            (r_dir / ".env").write_text("USER=u\nKEY_A=old\n", encoding="utf-8"); os.chmod(r_dir / ".env", 0o600)  # noqa: E702
            orig_write = runners._atomic_write_secret_env

            def _racy_write(p: Path, data: bytes, **kw) -> None:
                if p == r_dir / ".env":
                    p.write_text("USER=concurrent-edit\nKEY_A=old\n", encoding="utf-8"); os.chmod(p, 0o600)  # noqa: E702
                return orig_write(p, data, **kw)

            with mock.patch.object(runners, "_atomic_write_secret_env", side_effect=_racy_write):
                with self.assertRaisesRegex(runners.RunnerError, "concurrent modification"):
                    runners.run_runners_sync_env(source=src, dry_run=False, home=home, env={"HOME": str(home)})
            self.assertEqual((r_dir / ".env").read_text(encoding="utf-8"), "USER=concurrent-edit\nKEY_A=old\n")
            if os.name == "posix":
                (victim := home / "victim-dir").mkdir()
                moved = home / "moved-r1"

                def _swap_dir_write(p: Path, data: bytes, **kw) -> None:
                    if p == r_dir / ".env" and not moved.exists():
                        r_dir.rename(moved); r_dir.symlink_to(victim)  # noqa: E702
                    return orig_write(p, data, **kw)

                with mock.patch.object(runners, "_atomic_write_secret_env", side_effect=_swap_dir_write):
                    runners.run_runners_sync_env(source=src, dry_run=False, home=home, env={"HOME": str(home)})
                self.assertEqual(((victim / ".env").exists(), (moved / ".env").read_text(encoding="utf-8").splitlines(), stat.S_IMODE(os.lstat(moved / ".env").st_mode)), (False, ["USER=concurrent-edit", "KEY_A=new-val"], 0o600))
                r_dir.unlink(); moved.rename(r_dir)  # noqa: E702
            with mock.patch.object(runners, "MAX_ENV_FILE_BYTES", 64):
                (r_dir / ".env").write_text("KEEP=" + ("x" * 48) + "\n", encoding="utf-8"); os.chmod(r_dir / ".env", 0o600)  # noqa: E702
                src.write_text("SHARED=" + ("y" * 40) + "\n", encoding="utf-8"); os.chmod(src, 0o600)  # noqa: E702
                with self.assertRaisesRegex(runners.RunnerError, "exceeds maximum size"):
                    runners.run_runners_sync_env(source=src, home=home, env={"HOME": str(home)})
            with mock.patch.object(runners.os, "fstat", side_effect=OSError(5, "I/O error")):
                with self.assertRaisesRegex(runners.RunnerError, "cannot read"):
                    runners.run_runners_sync_env(source=src, home=home, env={"HOME": str(home)})

    def test_status_claude_oauth_expires_at_sanitization(self) -> None:
        with TemporaryDirectory() as tmp:
            home, venv = Path(tmp), _make_venv(Path(tmp))
            (r1 := home / "code-mower-audit-runners/r1").mkdir(parents=True)
            (r1 / ".runner").write_text(json.dumps({"agentName": "r1"}), encoding="utf-8")
            oauth_fixture = "fixture-secret-xyz"
            (r1 / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={venv / 'bin/python'}\nCLAUDE_CODE_OAUTH_TOKEN={oauth_fixture}\nCLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT=1799999999\n", encoding="utf-8")
            os.chmod(r1 / ".env", 0o600)
            ok_run = lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 2.1.0\n", "")  # noqa: E731
            rep1 = runners.run_runners_status(home=home, current_version="2.1.0", env={"HOME": str(home)}, run=ok_run)
            self.assertEqual((rep1["claude_oauth_expires_at"], "Claude OAuth expires at: 1799999999" in runners.render_runners_text(rep1), oauth_fixture in (json.dumps(rep1) + runners.render_runners_text(rep1))), ("1799999999", True, False))
            shared = home / ".config/code-mower/runner-shared.env"
            shared.parent.mkdir(parents=True)
            shared.write_text('CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT="2027-12-31T23:59:59Z"\n', encoding="utf-8")
            if os.name == "posix":
                os.chmod(shared, 0o644)
                self.assertEqual(runners.run_runners_status(home=home, current_version="2.1.0", env={"HOME": str(home)}, run=ok_run)["claude_oauth_expires_at"], "1799999999")
            os.chmod(shared, 0o600)
            self.assertEqual(runners.run_runners_status(home=home, current_version="2.1.0", env={"HOME": str(home)}, run=ok_run)["claude_oauth_expires_at"], "2027-12-31T23:59:59Z")
            for bad_val in ("fixture-not-a-timestamp-token", "2027-01-01 extra-junk", "9" * 41):
                shared.write_text(f"CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT={bad_val}\n", encoding="utf-8"); os.chmod(shared, 0o600)  # noqa: E702
                (r1 / ".env").write_text(f"USER=u\nLOGNAME=u\nSHELL=/bin/zsh\nLANG=en_US.UTF-8\nCODE_MOWER_PYTHON={venv / 'bin/python'}\nCLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT={bad_val}\n", encoding="utf-8"); os.chmod(r1 / ".env", 0o600)  # noqa: E702
                rep_bad = runners.run_runners_status(home=home, current_version="2.1.0", env={"HOME": str(home)}, run=ok_run)
                self.assertIsNone(rep_bad["claude_oauth_expires_at"])
                self.assertNotIn(bad_val, json.dumps(rep_bad) + runners.render_runners_text(rep_bad))
            # Remote status and text renderer also sanitize untrusted claude_oauth_expires_at
            rem_st = runners.run_runners_status(host="mac-mini.local", run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True, "action": "status", "cli_version": "2.1.0", "venv_path": "/v", "venv_version": "2.1.0", "runner_count": 0, "runners": [], "issues": [], "claude_oauth_expires_at": "bad-remote-secret"}), ""))
            self.assertIsNone(rem_st["claude_oauth_expires_at"])
            self.assertNotIn("bad-remote-secret", runners.render_runners_text({**rem_st, "claude_oauth_expires_at": "bad-remote-secret"}))
