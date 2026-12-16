"""Regression tests for zero-PAT GitHub App fallback and REST labels in agent PR labeler."""

from __future__ import annotations

import json, os, shutil, subprocess, sys, tempfile, unittest  # noqa: E401
from pathlib import Path
import yaml
from code_mower import config as cm_config, init as cm_init, upgrade

ROOT = Path(__file__).resolve().parents[1]
APP_TOKEN_PIN = "actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc"
CURRENT_SHA = "b" * 40
_MAPFILE_SHIM = (
    'if ! type mapfile >/dev/null 2>&1; then mapfile() { [ "${1:-}" = "-t" ] && shift; '
    'local _v="$1" _l; eval "${_v}=()"; while IFS= read -r _l || [ -n "${_l}" ]; do eval "${_v}+=(\\"\\${_l}\\")"; done; }; fi\n'
)


def _render_labeler(out_dir: Path, *, dispatch_secret: str = "DISPATCH_TOKEN") -> tuple[Path, str, dict]:
    starter = ROOT / "src/code_mower/templates/code-mower.example.yml"
    cfg = cm_config.load_config(starter)
    cfg.setdefault("owner_surface", {})["dispatch_token_env"] = dispatch_secret
    plan = cm_init.render_init_plan(cfg, profile_id="recommended", config_path=str(starter), package_command="code-mower", repo_root=ROOT)
    cm_init.apply_init_plan(plan, out_dir, source_root=ROOT)
    wf_path = out_dir / ".github/workflows/code-mower-agent-pr-labeler.yml"
    text = wf_path.read_text(encoding="utf-8")
    return wf_path, text, yaml.safe_load(text)


class ZeroPatAgentLabelerTests(unittest.TestCase):
    def test_app_token_fallback_gating_precedence_errors_and_actionlint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root_tmp = Path(tmp)
            wf_path, text, parsed = _render_labeler(root_tmp / "default")
            self.assertTrue("gh pr view" not in text and "gh pr edit" not in text)
            self.assertNotIn("GH_TOKEN", parsed["jobs"]["label"].get("env") or {})
            steps = {s.get("id"): s for s in parsed["jobs"]["label"]["steps"] if s.get("id")}
            chk, mint, apply = steps["app-token-check"], steps["app-token"], steps["apply"]
            self.assertEqual(chk["if"], "steps.plan.outputs.matched == 'true' && steps.plan.outputs.has_adds == 'true'")
            self.assertEqual(chk["env"]["HAS_DISPATCH_TOKEN"], "${{ secrets.DISPATCH_TOKEN != '' }}")
            self.assertEqual((mint["if"], mint["continue-on-error"], mint["uses"], mint["env"]), (
                "steps.app-token-check.outputs.enabled == 'true'", True, APP_TOKEN_PIN, {"NODE_USE_ENV_PROXY": "1"},
            ))
            self.assertEqual(mint["with"], {
                "app-id": "${{ secrets.CODE_MOWER_APP_ID }}", "private-key": "${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}",
                "permission-actions": "read", "permission-contents": "read", "permission-issues": "write", "permission-pull-requests": "write",
            })
            self.assertEqual(apply["env"]["GH_TOKEN"], "${{ secrets.DISPATCH_TOKEN || steps.app-token.outputs.token || '' }}")

            _, _, custom = _render_labeler(root_tmp / "custom", dispatch_secret="CUSTOM_DISPATCH_PAT")
            c_steps = {s.get("id"): s for s in custom["jobs"]["label"]["steps"] if s.get("id")}
            self.assertEqual(c_steps["app-token-check"]["env"]["HAS_DISPATCH_TOKEN"], "${{ secrets.CUSTOM_DISPATCH_PAT != '' }}")
            self.assertEqual(c_steps["apply"]["env"]["GH_TOKEN"], "${{ secrets.CUSTOM_DISPATCH_PAT || steps.app-token.outputs.token || '' }}")

            for has_disp, has_id, has_key, want in (("true", "true", "true", "false"), ("false", "true", "true", "true"), ("false", "true", "false", "false"), ("false", "false", "true", "false"), ("false", "false", "false", "false")):
                out_f = root_tmp / f"chk-{has_disp}-{has_id}-{has_key}.txt"
                out_f.write_text("", encoding="utf-8")
                subprocess.run(["bash", "-c", chk["run"]], env={**os.environ, "GITHUB_OUTPUT": str(out_f), "HAS_DISPATCH_TOKEN": has_disp, "HAS_APP_ID": has_id, "HAS_APP_PRIVATE_KEY": has_key}, capture_output=True, text=True, check=True)
                self.assertEqual(out_f.read_text("utf-8").strip(), f"enabled={want}")

            for enabled, outcome, want_substr in (("false", "skipped", "Neither DISPATCH_TOKEN nor CODE_MOWER_APP_ID + CODE_MOWER_APP_PRIVATE_KEY"), ("true", "failure", "Failed to mint GitHub App installation token (outcome=failure)")):
                res = subprocess.run(["bash", "-c", _MAPFILE_SHIM + apply["run"]], cwd=root_tmp, env={**os.environ, "GH_TOKEN": "", "APP_TOKEN_ENABLED": enabled, "APP_TOKEN_OUTCOME": outcome, "CODE_MOWER_DISPATCH_TOKEN_ENV": "DISPATCH_TOKEN"}, capture_output=True, text=True, check=False)
                self.assertTrue(res.returncode != 0 and want_substr in (res.stdout + res.stderr))

            if shutil.which("actionlint"):
                lint = subprocess.run(["actionlint", str(wf_path)], capture_output=True, text=True, check=False)
                self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)

    def test_rest_label_encoding_json_404_idempotency_and_retries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            _, _, parsed = _render_labeler(tdir / "gen")
            apply_run = next(s["run"] for s in parsed["jobs"]["label"]["steps"] if s.get("id") == "apply")
            work, bdir, logp, stp = tdir / "work", tdir / "bin", tdir / "gh.jsonl", tdir / "st.json"
            work.mkdir(); bdir.mkdir()  # noqa: E702
            (work / ".code-mower-agent-remove-labels.txt").write_text("builder:antigravity\nteam/review\n", "utf-8")
            (work / ".code-mower-agent-add-labels.txt").write_text('needs-codex-audit\nlabel:with "quote"\n', "utf-8")
            (work / ".code-mower-agent-lane-guards.tsv").write_text("", "utf-8")
            stp.write_text(json.dumps({"get": 0, "del": 0, "post": 0}), "utf-8")
            (bdir / "sleep").write_text("#!/bin/sh\nexit 0\n", "utf-8"); (bdir / "sleep").chmod(0o755)  # noqa: E702
            gh = bdir / "gh"
            gh.write_text(
                f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n"
                'a = sys.argv[1:]; sd = sys.stdin.read() if "--input" in a else ""\n'
                'Path(os.environ["L"]).open("a").write(json.dumps({"args": a, "stdin": sd}) + "\\n")\n'
                'st = json.loads(Path(os.environ["S"]).read_text()); j = " ".join(a)\n'
                'if a[:2] == ["api", "rate_limit"]: print("1"); sys.exit(0)\n'
                'if a[:1] == ["api"] and "/pulls/117" in j and "/reviews" not in j: print(os.environ["PR_HEAD_SHA"]); sys.exit(0)\n'
                'if a[:1] == ["api"] and ("/comments" in j or "/reviews" in j): print("[]"); sys.exit(0)\n'
                'if a[:1] == ["api"] and "/issues/117/labels?per_page=100" in j:\n'
                '  st["get"] += 1; Path(os.environ["S"]).write_text(json.dumps(st))\n'
                '  if st["get"] == 1: print("HTTP 429 rate limit", file=sys.stderr); sys.exit(1)\n'
                '  print("builder:antigravity" if st["del"] >= 3 and os.environ.get("DROP_ON_404") == "1" else "builder:antigravity\\nteam/review"); sys.exit(0)\n'
                'if a[:3] == ["api", "--method", "DELETE"]:\n'
                '  st["del"] += 1; Path(os.environ["S"]).write_text(json.dumps(st))\n'
                '  if st["del"] == 1: print("HTTP 429 API rate limit exceeded", file=sys.stderr); sys.exit(1)\n'
                '  if a[3].endswith("/team%2Freview"): print("gh: Label does not exist (HTTP 404)", file=sys.stderr); sys.exit(1)\n'
                '  sys.exit(0)\n'
                'if a[:3] == ["api", "--method", "POST"]:\n'
                '  st["post"] += 1; Path(os.environ["S"]).write_text(json.dumps(st))\n'
                '  if st["post"] == 1: print("HTTP 429 API rate limit exceeded", file=sys.stderr); sys.exit(1)\n',
                encoding="utf-8",
            )
            gh.chmod(0o755)
            res = subprocess.run(["bash", "-c", _MAPFILE_SHIM + apply_run], cwd=work, env={
                **os.environ, "PATH": f"{bdir}:{os.environ.get('PATH', '')}", "GH_TOKEN": "ghs_app_token",
                "PR_NUMBER": "117", "PR_HEAD_SHA": CURRENT_SHA, "PR_ACTION": "synchronize", "MATCHED_BUILDER_LANE": "", "MATCHED_BY_LABEL": "false",
                "GITHUB_REPOSITORY": "owner/repo", "CODE_MOWER_DISPATCH_TOKEN_ENV": "DISPATCH_TOKEN",
                "CODE_MOWER_AGENT_PR_RULES_JSON": parsed["env"]["CODE_MOWER_AGENT_PR_RULES_JSON"],
                "CODE_MOWER_AGENT_PR_AUDIT_LANES_JSON": parsed["env"]["CODE_MOWER_AGENT_PR_AUDIT_LANES_JSON"],
                "CODE_MOWER_AGENT_PR_TRUSTED_AUTHORS_JSON": parsed["env"]["CODE_MOWER_AGENT_PR_TRUSTED_AUTHORS_JSON"],
                "L": str(logp), "S": str(stp), "DROP_ON_404": "1",
            }, capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, res.stderr)
            calls = [json.loads(ln) for ln in logp.read_text("utf-8").splitlines() if ln.strip()]
            self.assertTrue(any(c["args"] == ["api", "--paginate", "repos/owner/repo/issues/117/labels?per_page=100", "--jq", ".[].name"] for c in calls))
            self.assertEqual([c["args"][3] for c in calls if c["args"][:3] == ["api", "--method", "DELETE"]], [
                "repos/owner/repo/issues/117/labels/builder%3Aantigravity",
                "repos/owner/repo/issues/117/labels/builder%3Aantigravity",
                "repos/owner/repo/issues/117/labels/team%2Freview",
            ])
            self.assertEqual([(c["args"][3], json.loads(c["stdin"])) for c in calls if c["args"][:3] == ["api", "--method", "POST"]], [
                ("repos/owner/repo/issues/117/labels", {"labels": ["needs-codex-audit", 'label:with "quote"']}),
                ("repos/owner/repo/issues/117/labels", {"labels": ["needs-codex-audit", 'label:with "quote"']}),
            ])
            # Generic HTTP 404 while target label still exists on live PR must fail closed.
            stp.write_text(json.dumps({"get": 1, "del": 2, "post": 0}), "utf-8")
            fail_res = subprocess.run(["bash", "-c", _MAPFILE_SHIM + apply_run], cwd=work, env={
                **os.environ, "PATH": f"{bdir}:{os.environ.get('PATH', '')}", "GH_TOKEN": "ghs_app_token",
                "PR_NUMBER": "117", "PR_HEAD_SHA": CURRENT_SHA, "PR_ACTION": "synchronize", "MATCHED_BUILDER_LANE": "", "MATCHED_BY_LABEL": "false",
                "GITHUB_REPOSITORY": "owner/repo", "CODE_MOWER_DISPATCH_TOKEN_ENV": "DISPATCH_TOKEN",
                "CODE_MOWER_AGENT_PR_RULES_JSON": parsed["env"]["CODE_MOWER_AGENT_PR_RULES_JSON"],
                "CODE_MOWER_AGENT_PR_AUDIT_LANES_JSON": parsed["env"]["CODE_MOWER_AGENT_PR_AUDIT_LANES_JSON"],
                "CODE_MOWER_AGENT_PR_TRUSTED_AUTHORS_JSON": parsed["env"]["CODE_MOWER_AGENT_PR_TRUSTED_AUTHORS_JSON"],
                "L": str(logp), "S": str(stp), "DROP_ON_404": "0",
            }, capture_output=True, text=True, check=False)
            self.assertNotEqual(fail_res.returncode, 0)

    def _v1160_labeler(self, repo: Path, prior_ver: str = "v1.16.0") -> tuple[Path, str]:
        pkg_root = ROOT / "src/code_mower"
        tmpl_path = pkg_root / "templates/workflows/code-mower-agent-pr-labeler.yml.j2"
        reconstructed = upgrade._reconstruct_prior_workflow_templates(tmpl_path.name, tmpl_path.read_text("utf-8"), upgrade._load_workflow_baselines(ROOT, pkg_root))
        self.assertEqual([ver for ver, _ in reconstructed], ["v1.17.0", "v1.16.0", "v1.11.2", "v1.11.0"])
        self.assertTrue(upgrade._has_flow_token_binding("jobs:\n  j:\n    steps:\n      - env: { GH_TOKEN: ${{ secrets.TOK }} }\n        run: echo ok\n"))
        config = repo / "code-mower.yml"
        config.write_text((pkg_root / "templates/code-mower.example.yml").read_text("utf-8"), "utf-8")
        plan = cm_init.render_init_plan(cm_config.load_config(config), profile_id="recommended", config_path=str(config),
                                       package_command="code-mower", repo_root=repo, source_kind="explicit_repository_config")
        cm_init.apply_init_plan(plan, repo, source_root=ROOT)
        entry = next(e for e in plan.data["generated_files"] if e["path"] == cm_init.AGENT_PR_LABELER_WORKFLOW_PATH)
        return repo / entry["path"], upgrade._render_workflow_template_text(cm_init, dict(reconstructed)[prior_ver], entry)

    def test_v1160_agent_labeler_upgrades_cleanly_without_overrides(self) -> None:
        for prior_ver in ("v1.17.0", "v1.16.0"):
            with self.subTest(prior_ver=prior_ver), tempfile.TemporaryDirectory() as tmp:
                path, old = self._v1160_labeler(Path(tmp), prior_ver)
                path.write_text(old, "utf-8")
                res, code = upgrade.run_upgrade(repo=tmp, profile="recommended", no_actionlint=True)
                self.assertEqual((code, res.get("preserved_overrides")), (0, []))
                upgraded = path.read_text("utf-8")
                self.assertTrue(APP_TOKEN_PIN in upgraded and "gh pr edit" not in upgraded and not upgrade._has_flow_token_binding(upgraded))

    def test_v1160_labeler_migrates_job_token_with_customizations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path, old = self._v1160_labeler(Path(tmp))
            for secret, suffix, permissions in (
                ("DISPATCH_TOKEN", " || ''", True),
                ("CUSTOM_LABEL_PAT", " || ''", True),
                ("CUSTOM_LABEL_PAT", "", False),
            ):
                with self.subTest(secret=secret, suffix=suffix):
                    text = old.replace("secrets.DISPATCH_TOKEN || '' }}", f"secrets.{secret}{suffix}" + " }}  # Label PAT")
                    if permissions:
                        text = text.replace("  actions: read", "  actions: read\n  contents: read")
                    path.write_text("# Local label policy\n" + text, "utf-8")
                    report, code = upgrade.run_upgrade(repo=tmp, profile="recommended", no_actionlint=True)
                    self.assertEqual(code, 0)
                    workflow = yaml.safe_load(path.read_text("utf-8"))
                    self.assertEqual(workflow["permissions"], yaml.safe_load(text)["permissions"])
                    job = workflow["jobs"]["label"]
                    self.assertNotIn("GH_TOKEN", job["env"])
                    steps = {s["id"]: s for s in job["steps"]}
                    self.assertEqual(steps["app-token"]["uses"], APP_TOKEN_PIN)
                    apply_token = "${{ secrets." + secret + " || steps.app-token.outputs.token || '' }}"
                    self.assertEqual(steps["apply"]["env"]["GH_TOKEN"], apply_token)
                    self.assertEqual(steps["app-token-check"]["env"]["HAS_DISPATCH_TOKEN"], "${{ secrets." + secret + " != '' }}")
                    tokens = [o["preserved"] for o in report["preserved_overrides"] if o["kind"] == "token_binding"]
                    self.assertEqual(tokens, [apply_token] if secret != "DISPATCH_TOKEN" else [])
                    if shutil.which("actionlint"):
                        subprocess.run(["actionlint", str(path)], check=True)
                    _, code = upgrade.run_upgrade(repo=tmp, profile="recommended", check=True, no_actionlint=True)
                    self.assertEqual(code, 0)

    def test_v1160_labeler_direct_token_move(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path, old = self._v1160_labeler(Path(tmp))
            rel = cm_init.AGENT_PR_LABELER_WORKFLOW_PATH.replace("/", "\\")
            other = (
                "\n  other:\n    runs-on: ubuntu-latest\n    env:\n"
                "      GH_TOKEN: ${{ github.token }}  # Other job\n    steps:\n      - run: echo ok\n"
            )
            custom = old.replace("secrets.DISPATCH_TOKEN", "secrets.CUSTOM_LABEL_PAT") + other
            target = path.read_text("utf-8") + other
            merged, changed = upgrade._preserve_github_app_token_step(custom, target, rel)
            self.assertEqual((merged, changed), (target.replace("secrets.DISPATCH_TOKEN", "secrets.CUSTOM_LABEL_PAT"), True))

    def test_v1160_labeler_rejects_unknown_bindings_and_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path, old = self._v1160_labeler(Path(tmp))
            generated = path.read_text("utf-8")
            for binding in ("${{ secrets.ONE || secrets.TWO }}", "literal", "${{ secrets.ONE }}\n      GITHUB_TOKEN: ${{ github.token }}"):
                with self.subTest(binding=binding), self.assertRaises(upgrade.UpgradeError):
                    path.write_text(old.replace("${{ secrets.DISPATCH_TOKEN || '' }}", binding), "utf-8")
                    upgrade.run_upgrade(repo=tmp, profile="recommended", no_actionlint=True)
            rel = cm_init.AGENT_PR_LABELER_WORKFLOW_PATH
            custom = old.replace("secrets.DISPATCH_TOKEN", "secrets.CUSTOM_LABEL_PAT")
            with self.assertRaises(upgrade.UpgradeError):
                upgrade._verify_yaml_token_bindings_preserved(upgrade._collect_yaml_token_bindings(custom), generated, rel)
            with self.assertRaises(upgrade.UpgradeError):
                extra = custom.replace("      PR_NUMBER:", "      DISPATCH_TOKEN: ${{ secrets.EXTRA }}\n      PR_NUMBER:")
                upgrade._preserve_github_app_token_step(extra, generated, rel, allowed_token_bindings={("job:label", "GH_TOKEN")})
            for source, target, workflow in (
                (old, generated, ".github/workflows/other.yml"),
                (old.replace("  label:", "  other:"), generated.replace("  label:", "  other:"), rel),
                (old, generated.replace("id: apply", "id: other"), rel),
                (custom, generated.replace("id: app-token-check", "id: other"), rel),
                (custom, generated.replace("id: plan", "id: app-token-check"), rel),
                (custom, generated.replace("HAS_DISPATCH_TOKEN:", "OTHER:"), rel),
                (custom, generated.replace("secrets.DISPATCH_TOKEN !=", "secrets.OTHER !="), rel),
                (old, generated.replace("steps.app-token.outputs.token", "github.token"), rel),
            ):
                with self.assertRaises(upgrade.UpgradeError):
                    upgrade._preserve_github_app_token_step(source, target, workflow)


if __name__ == "__main__":
    unittest.main()
