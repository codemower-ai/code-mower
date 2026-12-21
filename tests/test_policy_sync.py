from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json, os, subprocess, tempfile, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

from code_mower import cli as code_mower_cli, policy_spec, policy_sync
from code_mower.github_app import policy_parity


def _run_sync(argv: list[str]) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = code_mower_cli.main(["policy", "sync-cloud", *argv])
    return rc, out.getvalue(), err.getvalue()


class PolicySyncCloudTests(unittest.TestCase):
    def test_validate_repo_slug_and_infer_from_git_origin(self) -> None:
        self.assertEqual((policy_sync.validate_repo_slug("Acme/Widget.App_1-2"), policy_sync.validate_repo_slug("acme/.github")), ("acme/widget.app_1-2", "acme/.github"))
        for bad in ("", "acme", "acme/a/b", "../repo", "acme/..", "acme/.", "-bad/repo", "acme/bad repo", "acme/widget\n", " acme/widget "):
            self.assertRaises(policy_sync.PolicySyncError, policy_sync.validate_repo_slug, bad)
        for url, want in (("https://github.com/Acme/Widget.git\n", "acme/widget"), ("https://token@github.com/Acme/My.Repo", "acme/my.repo"), ("git@github.com:Acme/Widget.git", "acme/widget"), ("ssh://git@github.com/Acme/Widget.git", "acme/widget")):
            self.assertEqual(policy_sync.infer_repo_slug(git_runner=mock.Mock(return_value=subprocess.CompletedProcess(["git"], 0, url, ""))), want)
        for bad_url in ("file:///tmp/repo\n", "https://gitlab.com/acme/widget.git\n", "git@bitbucket.org:acme/widget.git\n", "https://sub.github.com/acme/widget.git\n", "https://notgithub.com/acme/widget.git\n", "https://evil-github.com/acme/widget\n", "https://github.com.evil.com/acme/widget\n", "https://evil.com/github.com/acme/widget.git\n", "https://user@evilgithub.com/acme/widget\n", "https://github.com@evil.com/acme/widget.git\n", "https://evil.com\\@github.com/acme/widget.git\n", "https://user@evil.com@github.com/acme/widget.git\n", "https://github.com/acme/widget?x=1\n", "https://github.com:badport/acme/widget.git\n", "ssh://git@sub.github.com/acme/widget.git\n", "ssh://user@github.com/acme/widget.git\n", "git@notgithub.com:acme/widget.git\n"):
            self.assertRaises(policy_sync.PolicySyncError, policy_sync.infer_repo_slug, git_runner=mock.Mock(return_value=subprocess.CompletedProcess(["git"], 0, bad_url, "")))
        self.assertRaises(policy_sync.PolicySyncError, policy_sync.infer_repo_slug, git_runner=mock.Mock(return_value=subprocess.CompletedProcess(["git"], 1, "", "no origin")))

    def test_dry_run_v2_solo_minimal_and_flow_v1_autodiscovery_merge_and_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, existing_file, out_file = Path(tmp), Path(tmp) / "existing.json", Path(tmp) / "merged.json"
            p2 = root / ".code-mower" / "policy.yml"
            p2.parent.mkdir(parents=True)
            p2.write_text(policy_spec.render_policy_yml("team", protected_paths=["billing/"], max_pr_lines=500), encoding="utf-8")
            existing_file.write_text(json.dumps({"Other/Repo": {"p2_round_limit": 3, "protected_paths": ["ops/"]}, "Acme/Widget": {"p2_round_limit": 2}}), encoding="utf-8")
            cwd = os.getcwd()
            try:
                os.chdir(root)
                rc, out, err = _run_sync(["--repo", "Acme/Widget", "--existing-json", str(existing_file), "--output", str(out_file), "--json"])
                payload = json.loads(out)
                self.assertEqual((rc, err, out_file.exists(), payload["mode"], payload["applied"], payload["change"], payload["repo"], payload["preserved_repos"]), (0, "", False, "dry_run", False, "updated", "acme/widget", ["other/repo"]))
                self.assertEqual((list(payload["merged_policies"]), payload["merged_policies"]["other/repo"], payload["projection"]["max_pr_lines"]), (["acme/widget", "other/repo"], {"p2_round_limit": 3, "protected_paths": ["ops/"]}, 500))
                self.assertTrue("pr_ops_config" in payload["projection"] and payload["diff"]["unified"] and policy_parity.parse_repo_policy_projection(payload["projection"]).policy_error is None)
                rc_txt, out_txt, err_txt = _run_sync(["--repo", "acme/widget", "--dry-run"])
                self.assertEqual((rc_txt, err_txt, "Code Mower Policy Sync Cloud (dry_run)" in out_txt, "Projection JSON:" in out_txt), (0, "", True, True))
            finally:
                os.chdir(cwd)
            min_v2, solo_v2, flow_v1 = root / "min-v2.yml", root / "solo-v2.yml", root / "flow-v1.yml"
            min_v2.write_text("version: 2\n", encoding="utf-8")
            solo_v2.write_text("version: 2\npreset: solo\nlanes: [codex]\n", encoding="utf-8")
            flow_v1.write_text('version: 1\nproject: {name: demo, state_dir: /tmp/s}\nrepositories: [{slug: acme/v1, default_branch: main}]\nowner_surface: {owner_login: repo-owner}\naudit: {p2_round_limit: 4, protected_paths: ["security/"]}\ngate: {publisher: cloud_app}\nlanes: {codex: {type: audit, driver: local_cli, provider: codex, merge_authority: true, labels: {needs: needs-codex-audit, done: codex-audit-done, blocked: codex-audit-blocked}}}\n', encoding="utf-8")
            rc_m2, out_m2, err_m2 = _run_sync(["--repo", "acme/min", "--policy", str(min_v2), "--json"])
            rc_s2, out_s2, err_s2 = _run_sync(["--repo", "acme/solo", "--policy", str(solo_v2), "--json"])
            rc_v1, out_v1, err_v1 = _run_sync(["--repo", "acme/v1", "--policy", str(flow_v1), "--json"])
            rc_repo, _, err_repo = _run_sync(["--repo", "acme/dogfood", "--policy", str(Path(__file__).resolve().parents[1] / "code-mower.yml"), "--json"])
            p_m2, p_s2, p_v1 = json.loads(out_m2), json.loads(out_s2), json.loads(out_v1)
            self.assertEqual((rc_m2, err_m2, "max_pr_lines" in p_m2["projection"], rc_s2, err_s2, p_s2["projection"]["p2_round_limit"], rc_v1, err_v1, p_v1["projection"]["p2_round_limit"], p_v1["projection"]["owner_logins"], rc_repo, err_repo), (0, "", False, 0, "", 6, 0, "", 4, ["repo-owner"], 0, ""))
            am_v1 = root / "am-v1.yml"
            am_v1.write_text(flow_v1.read_text(encoding="utf-8") + 'auto_merge: {enabled: true, method: squash, require_label: "code-mower:auto-merge"}\n', encoding="utf-8")
            rc_am, out_am, err_am = _run_sync(["--repo", "acme/v1", "--policy", str(am_v1), "--json"])
            self.assertEqual((rc_am, err_am, json.loads(out_am)["projection"]["auto_merge"]), (0, "", {"enabled": True, "method": "squash", "require_label": "code-mower:auto-merge", "delete_branch": True}))

    def test_apply_safe_merge_atomic_output_and_railway_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p2, existing, out_file = root / "policy.yml", root / "existing.json", root / "out" / "policies.json"
            p2.write_text(policy_spec.render_policy_yml("regulated", protected_paths=["ledger/"]), encoding="utf-8")
            existing.write_text(json.dumps({"z-org/keep": {"gate_publisher": "cloud_app"}}), encoding="utf-8")
            clean_env = {k: v for k, v in os.environ.items() if k not in {policy_sync.CLOUD_GATE_URL_ENV, policy_sync.DEFAULT_WORKER_TOKEN_ENV}} | {"CODE_MOWER_CONFIG_DIR": str(root / "empty-cfg")}
            self.enterContext(mock.patch.dict(os.environ, clean_env, clear=True))
            for argv, expected_msg in (
                (["--repo", "acme/widget", "--policy", str(p2), "--apply"], "requires exactly one target"),
                (["--repo", "acme/widget", "--policy", str(p2), "--existing-json", str(existing), "--output", str(out_file), "--railway-service", "cloud-gate", "--apply"], "requires exactly one target"),
                (["--repo", "acme/widget", "--policy", str(p2), "--output", str(out_file), "--cloud-gate-url", "https://gate.example.com", "--apply"], "requires exactly one target"),
                (["--repo", "acme/widget", "--policy", str(p2), "--railway-service", "cloud-gate", "--apply"], "requires --existing-json"),
                (["--repo", "acme/widget", "--policy", str(p2), "--output", str(existing), "--apply"], "will not overwrite existing output file"),
                (["--repo", "acme/widget", "--policy", str(p2), "--existing-json", str(existing), "--output", str(p2), "--apply"], "must not overwrite source policy file"),
                (["--repo", "acme/widget", "--policy", str(p2), "--existing-json", str(p2), "--dry-run"], "must not match source policy file"),
                (["--repo", "acme/widget", "--policy", str(p2), "--cloud-gate-url", "http://gate.example.com", "--dry-run"], "clean https://"),
                (["--repo", "acme/widget", "--policy", str(p2), "--cloud-gate-url", "https://u:p@gate.example.com", "--dry-run"], "embedded credentials"),
            ):
                rc_bad, _, err_bad = _run_sync(argv)
                self.assertEqual((rc_bad, expected_msg in err_bad), (1, True))
            res_out = policy_sync.sync_cloud_policy(repo="Acme/Widget", policy_path=p2, existing_json_path=existing, output_path=out_file, apply=True)
            written = json.loads(out_file.read_text(encoding="utf-8"))
            captured: list[tuple[list[str], dict]] = []
            res_rw = policy_sync.sync_cloud_policy(repo="Acme/Widget", policy_path=p2, existing_json_path=existing, railway_service="cloud-gate-prod", apply=True, railway_runner=lambda c, **k: captured.append((c, k)) or subprocess.CompletedProcess(c, 0, "ok\n", ""))
            cmd, kw = captured[0]
            self.assertEqual((res_out["applied"], res_rw["applied"], list(written), written["z-org/keep"], kw["shell"], cmd[:5], cmd[5].startswith(f"{policy_sync.RAILWAY_ENV_VAR}="), json.loads(cmd[5].split("=", 1)[1])), (True, True, ["acme/widget", "z-org/keep"], {"gate_publisher": "cloud_app"}, False, ["railway", "variables", "--service", "cloud-gate-prod", "--set"], True, written))
            res_same = policy_sync.sync_cloud_policy(repo="acme/widget", policy_path=p2, existing_json_path=out_file, apply=False)
            self.assertEqual((res_same["change"], res_same["diff"]["changed_keys"], res_same["diff"]["unified"]), ("unchanged", [], []))
            for runner in (lambda c, **_k: subprocess.CompletedProcess(c, 1, "SECRET_TOKEN=supersecret", "SECRET_ERR=leak"), lambda c, **_k: (_ for _ in ()).throw(subprocess.TimeoutExpired(c, 30))):
                with self.assertRaises(policy_sync.PolicySyncError) as ctx:
                    policy_sync.sync_cloud_policy(repo="acme/widget", policy_path=p2, existing_json_path=existing, railway_service="cloud-gate", apply=True, railway_runner=runner)
                self.assertTrue(all(s not in str(ctx.exception) for s in ("supersecret", "leak", "z-org/keep", "CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON")))
            with mock.patch.object(policy_sync, "MAX_POLICIES_JSON_BYTES", 200):
                railway_mock = mock.Mock(return_value=subprocess.CompletedProcess(["railway"], 0, "ok\n", ""))
                self.assertRaisesRegex(policy_sync.PolicySyncError, "exceeds maximum size", policy_sync.sync_cloud_policy, repo="acme/widget", policy_path=p2, output_path=root / "too-big.json", apply=True)
                self.assertRaisesRegex(policy_sync.PolicySyncError, "exceeds maximum size", policy_sync.apply_railway_variable, "cloud-gate", written, runner=railway_mock)
                self.assertEqual(((root / "too-big.json").exists(), railway_mock.called), (False, False))

    def test_fail_closed_symlinks_fifo_invalid_existing_legacy_and_cli_help(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_pol, sym_pol, sym_out, bad_pol, dup_json, bad_existing, deep_json, nan_json, big_int_json, no_write, bad_v1, bad_excl, fifo = (root / n for n in ("real.yml", "sym.yml", "sym-out.json", "bad.yml", "dup.json", "bad-ex.json", "deep.json", "nan.json", "bigint.json", "no-write.json", "bad-v1.yml", "bad-excl.yml", "pipe.yml"))
            real_pol.write_text(policy_spec.render_policy_yml("team"), encoding="utf-8")
            sym_pol.symlink_to(real_pol)
            sym_out.symlink_to(root / "target.json")
            bad_pol.write_text("version: 2\nunknown_knob: true\n", encoding="utf-8")
            dup_json.write_text('{"acme/a": {}, "Acme/A": {}}', encoding="utf-8")
            bad_existing.write_text('{"other/repo": {"typo": true}}', encoding="utf-8")
            deep_json.write_text("[" * 2000 + "]" * 2000, encoding="utf-8")
            nan_json.write_text('{"acme/a": NaN}', encoding="utf-8")
            big_int_json.write_text('{"acme/a": ' + "9" * 5000 + "}", encoding="utf-8")
            bad_v1.write_text("version: 1\naudit:\n  bogus: true\n", encoding="utf-8")
            bad_excl.write_text('version: 1\nproject: {name: d, state_dir: /tmp/s}\nrepositories: [{slug: a/b, default_branch: main}]\nmerge_authority_excludes_author: false\nlanes: {codex: {type: audit, driver: local_cli, provider: codex, merge_authority: true, labels: {needs: n, done: d, blocked: b}}}\n', encoding="utf-8")
            os.mkfifo(fifo)
            for argv in (["--repo", "acme/widget", "--policy", str(sym_pol)], ["--repo", "acme/widget", "--policy", str(fifo)], ["--repo", "acme/widget", "--policy", str(bad_pol)], ["--repo", "acme/widget", "--policy", str(bad_v1)], ["--repo", "acme/widget", "--policy", str(bad_excl)], ["--repo", "acme/widget", "--policy", str(real_pol), "--output", str(sym_out), "--apply"], ["--repo", "acme/widget", "--policy", str(real_pol), "--existing-json", str(dup_json)], ["--repo", "acme/widget", "--policy", str(real_pol), "--existing-json", str(bad_existing)], ["--repo", "acme/widget", "--policy", str(real_pol), "--existing-json", str(deep_json), "--output", str(no_write), "--apply"], ["--repo", "acme/widget", "--policy", str(real_pol), "--existing-json", str(nan_json), "--output", str(no_write), "--apply"], ["--repo", "acme/widget", "--policy", str(real_pol), "--existing-json", str(big_int_json), "--output", str(no_write), "--apply"], ["--repo", "acme/widget", "--policy", str(real_pol), "--railway-service=-bad;rm", "--apply"], ["--repo", "acme/widget", "--policy", str(real_pol), "--railway-service", "bad;rm", "--apply"]):
                rc, _, err = _run_sync(argv)
                self.assertEqual((rc, "error:" in err, no_write.exists()), (1, True, False))
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as r1:
                code_mower_cli.main(["policy", "sync-cloud", "--dry-run", "--apply"])
            with redirect_stdout(StringIO()) as out, self.assertRaises(SystemExit) as r2:
                code_mower_cli.main(["policy", "--help"])
            self.assertEqual((r1.exception.code, r2.exception.code, "sync-cloud" in out.getvalue()), (2, 0, True))

    def test_cloud_gate_url_and_worker_env_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, wenv = Path(tmp) / "cfg", Path(tmp) / "cfg" / "worker.env"
            cfg.mkdir(mode=0o700)
            (cfg / "fleet.json").write_text(json.dumps({"cloud_gate_url": "https://gate.example.com/"}), encoding="utf-8")
            env = {"CODE_MOWER_CONFIG_DIR": str(cfg)}
            wenv.write_text('export CODE_MOWER_POLICY_SYNC_TOKEN="tok-from-file"\n', encoding="utf-8")
            os.chmod(wenv, 0o644)
            self.assertRaisesRegex(policy_sync.PolicySyncError, "0600", policy_sync.resolve_worker_token, env=env)
            os.chmod(wenv, 0o600)
            self.assertEqual((policy_sync.resolve_cloud_gate_url(None, env=env), policy_sync.resolve_cloud_gate_url(None, env=env | {policy_sync.CLOUD_GATE_URL_ENV: "http://127.0.0.1:8080/"}), policy_sync.resolve_worker_token(env=env), policy_sync.resolve_worker_token(env=env | {"CODE_MOWER_POLICY_SYNC_TOKEN": "tok-env"})), ("https://gate.example.com", "http://127.0.0.1:8080", "tok-from-file", "tok-env"))
            self.assertRaises(policy_sync.PolicySyncError, policy_sync.resolve_worker_token, "bad-env", env=env)

    def test_retired_policy_sync_410_and_cli_guidance(self) -> None:
        from io import BytesIO
        from urllib import error as url_error

        def _err_410(body: bytes) -> url_error.HTTPError:
            return url_error.HTTPError("https://gate.example.com/policy-sync", 410, "Gone", {}, BytesIO(body))

        detail_body = json.dumps({"error": "policy_sync_retired", "detail": "POST /policy-sync is retired; commit .code-mower/policy.yml and enable CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ=1"}).encode()
        for body, pat in ((detail_body, "CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ=1"), (b"gone", "commit .code-mower/policy.yml")):
            opener = mock.Mock(open=mock.Mock(side_effect=_err_410(body)))
            with mock.patch.object(policy_sync.url_request, "build_opener", return_value=opener), self.assertRaisesRegex(policy_sync.PolicySyncError, pat):
                policy_sync.apply_cloud_gate_policy("https://gate.example.com", "acme/widget", {"p2_round_limit": 4}, worker_token="tok")
        with redirect_stdout(StringIO()) as help_out, self.assertRaises(SystemExit) as r_help:
            code_mower_cli.main(["policy", "sync-cloud", "--help"])
        self.assertEqual((r_help.exception.code, "POST /policy-sync is retired" in help_out.getvalue()), (0, True))
        with tempfile.TemporaryDirectory() as tmp:
            pol = Path(tmp) / "policy.yml"
            pol.write_text(policy_spec.render_policy_yml("team"), encoding="utf-8")
            clean_env = {k: v for k, v in os.environ.items() if k != policy_sync.DEFAULT_POLICY_SYNC_TOKEN_ENV} | {"CODE_MOWER_CONFIG_DIR": str(Path(tmp) / "empty-cfg")}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                rc, _, err = _run_sync(["--repo", "acme/widget", "--policy", str(pol), "--cloud-gate-url", "https://gate.example.com", "--apply"])
            self.assertEqual((rc, "POST /policy-sync is retired" in err), (1, True))


if __name__ == "__main__":
    unittest.main()
