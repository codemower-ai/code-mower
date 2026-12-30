"""Focused tests for audit.blocker_severities config schema and helpers (#1238)."""
from __future__ import annotations
import io, unittest  # noqa: E401
from contextlib import redirect_stderr
from dataclasses import dataclass
from pathlib import Path
from code_mower import config as cfg_mod
STARTER_CONFIG = Path(__file__).resolve().parents[1] / "src" / "code_mower" / "templates" / "code-mower.example.yml"
@dataclass(frozen=True)
class _Verdict:
    verdict: str; p0_count: int = 0; p1_count: int = 0; p2_count: int = 1; p3_count: int = 0; mismatch_note: str = ""; policy_profile: str | None = None; blocker_severities: frozenset[str] | None = None  # noqa: E702


class BlockerSeveritiesConfigTests(unittest.TestCase):
    def test_validation_formatting_and_rejections(self) -> None:
        base = cfg_mod.load_config(STARTER_CONFIG)
        self.assertEqual((cfg_mod.validate_config(base), cfg_mod.configured_blocker_severities(base), cfg_mod.parse_blocker_severities(None), cfg_mod.format_blocker_policy(["P0", "P1"]), cfg_mod.format_blocker_policy(None), cfg_mod.parse_blocker_severities("P0,P1", allow_csv=True)), ([], None, frozenset({"P0", "P1", "P2"}), "any P0/P1 -> BLOCKED", "any P0/P1/P2 -> BLOCKED", frozenset({"P0", "P1"})))
        for raw, exp in ((["P0", "P1"], {"P0", "P1"}), (["p1", "p0"], {"P0", "P1"}), (["P0", "P1", "P2"], {"P0", "P1", "P2"})):
            cfg = {**base, "audit": {**base.get("audit", {}), "blocker_severities": raw}}; self.assertEqual((cfg_mod.validate_config(cfg), cfg_mod.configured_blocker_severities(cfg)), ([], frozenset(exp)))  # noqa: E702
        for bad in ([], ["P0"], ["P1"], ["P0", "P2"], ["P1", "P2"], ["P0", "P1", "P3"], ["P0", "P1", "P2", "P3"], ["P0", "P1", "SECRET_BAD_TOKEN"], ["P0", 1], "P0,P1", None, 123, True, {}):
            cfg = {**base, "audit": {**base.get("audit", {}), "blocker_severities": bad}}; issues = [i for i in cfg_mod.validate_config(cfg) if i.path == "audit.blocker_severities"]  # noqa: E702
            with self.assertRaises(ValueError, msg=repr(bad)) as val_ctx: cfg_mod.configured_blocker_severities(cfg)  # noqa: E701
            self.assertTrue(len(issues) == 1 and "SECRET_BAD_TOKEN" not in issues[0].message and "SECRET_BAD_TOKEN" not in str(val_ctx.exception), msg=repr(bad))
        for bad_csv in ("", "P0", "P0,P1,P3", "P0,SECRET_BAD_TOKEN", "P0,,P1"):
            with self.assertRaises(ValueError, msg=repr(bad_csv)) as exc_ctx: cfg_mod.parse_blocker_severities(bad_csv, allow_csv=True)  # noqa: E701
            self.assertNotIn("SECRET_BAD_TOKEN", str(exc_ctx.exception))

    def test_trusted_loader_fail_closed_critical_paths_and_combined_apply(self) -> None:
        sha = "deadbeef" * 5
        ok_ls = f"100644 blob {'a' * 40} 42\t.code-mower/policy.yml\n"
        big_ls = f"100644 blob {'a' * 40} {cfg_mod.MAX_TRUSTED_CONFIG_BYTES + 1}\t.code-mower/policy.yml\n"
        self.assertEqual((cfg_mod.load_trusted_blocker_severities(Path("."), sha, lambda _r, _a: ""), cfg_mod.load_trusted_blocker_severities(Path("."), sha, lambda _r, a: ok_ls if a[0] == "ls-tree" else "version: 2\npreset: solo\n")), (None, frozenset({"P0", "P1"})))
        for bad_git in (
            lambda _r, _a: (_ for _ in ()).throw(RuntimeError("git failed")),
            *[lambda _r, a, ls=ls: ls if a[0] == "ls-tree" else (_ for _ in ()).throw(AssertionError("show ran")) for ls in (big_ls, f"120000 blob {'a' * 40} 10\t.code-mower/policy.yml\n")],
            lambda _r, a: ok_ls if a[0] == "ls-tree" else (_ for _ in ()).throw(RuntimeError("show failed")),
            *[lambda _r, a, txt=txt: ok_ls if a[0] == "ls-tree" else txt for txt in (": bad\n", "version: 2\npreset: team\nblocking:\n  severities: [P0, SECRET_BAD_TOKEN]\n", "version: 2\npreset: SECRET_BAD_TOKEN\n")],
        ):
            err_buf = io.StringIO(); loaded = None  # noqa: E702
            with redirect_stderr(err_buf): loaded = cfg_mod.load_trusted_blocker_severities(Path("."), sha, bad_git)  # noqa: E701
            self.assertTrue("SECRET_BAD_TOKEN" not in err_buf.getvalue() and "failing closed to P0/P1/P2" in err_buf.getvalue() and (loaded, cfg_mod.resolve_effective_blocker_severities(loaded, cfg_mod.policy_profiles.resolve_policy_profile("solo"))[1]) == (frozenset({"P0", "P1", "P2"}), frozenset({"P0", "P1", "P2"})))
        for cfg_text, exp_p in (("version: 2\npreset: regulated\n", "regulated"), ("version: 2\npreset: team\n", "team")):
            t_b, t_p = cfg_mod.load_trusted_audit_policy(Path("."), sha, lambda _r, a, c=cfg_text: ok_ls if a[0] == "ls-tree" else c); m_b, m_p = cfg_mod.merge_trusted_audit_policy(None, None, t_b, t_p)  # noqa: E702
            self.assertEqual((t_b, t_p, cfg_mod.resolve_live_blocker_policy(m_p, {"docs/": "solo"}, m_b, ("docs/readme.md",))[1]), (frozenset({"P0", "P1", "P2"}), exp_p, frozenset({"P0", "P1", "P2"})))
        self.assertEqual((cfg_mod.resolve_live_blocker_policy(None, {}, frozenset({"P0", "P1"}), ("src/app.py",))[1], cfg_mod.resolve_live_blocker_policy("team", {"docs/": "solo"}, frozenset({"P0", "P1"}), ("docs/readme.md",))[1], cfg_mod.resolve_live_blocker_policy("regulated", {"docs/": "solo"}, frozenset({"P0", "P1"}), ("docs/readme.md",))[1], cfg_mod.resolve_live_blocker_policy("team", {"docs/": "solo"}, None, ("docs/readme.md",))[1]), (frozenset({"P0", "P1"}), frozenset({"P0", "P1", "P2"}), frozenset({"P0", "P1", "P2"}), frozenset({"P0", "P1"})))
        for crit in ((".github/workflows/ci.yml",), (".github/workflows",), ("auth/jwt.py",), ("auth",), ("src/auth",), ("src/code_mower/config.py",), None, ()):
            for floor in (frozenset({"P0", "P1"}), frozenset({"P0", "P1", "P2"})): res, eff, _ = cfg_mod.resolve_live_blocker_policy(None, {}, floor, crit); self.assertEqual((res.profile.name if res else None, eff), ("regulated", frozenset({"P0", "P1", "P2"})))  # noqa: E701,E702
        bv, pv = cfg_mod.apply_blocker_severities_to_verdict(_Verdict("BLOCKED"), frozenset({"P0", "P1", "P2"}), policy_profile="solo"), cfg_mod.apply_blocker_severities_to_verdict(_Verdict("PASS"), frozenset({"P0", "P1", "P2"}), policy_profile="solo")
        self.assertTrue((bv.verdict, bv.mismatch_note, cfg_mod.format_verdict_policy_note(bv)) == ("BLOCKED", "", "(blocker policy: any P0/P1/P2 -> BLOCKED)") and pv.verdict == "BLOCKED" and "declared pass" in pv.mismatch_note)

    def test_branch_protection_config_schema_defaults_and_validation(self) -> None:
        base = cfg_mod.load_config(STARTER_CONFIG)
        self.assertEqual(cfg_mod.branch_protection_from_config(base), cfg_mod.BranchProtectionConfig())
        parsed_yaml = cfg_mod.load_config_text("branch_protection:\n  enabled: true\n  strict: true\n  require_pr: true\n  required_approvals: 2\n  required_checks: [test, lint, test]\n  require_gate: gate\n")
        bp = cfg_mod.branch_protection_from_config(parsed_yaml)
        self.assertEqual((bp.enabled, bp.strict, bp.require_pr, bp.required_approvals, bp.required_checks, bp.require_gate), (True, True, True, 2, ("test", "lint"), "gate"))
        self.assertEqual(cfg_mod.validate_config({**base, **parsed_yaml}), [])
        self.assertEqual(cfg_mod.validate_config({**base, "branch_protection": {"enabled": False, "require_pr": False, "required_approvals": 0, "required_checks": [], "require_gate": "ci"}}), [])
        for bad_bp in ("bad", {"unknown_key": True}, {"enabled": "yes"}, {"strict": 1}, {"require_pr": "true"}, {"required_approvals": -1}, {"required_approvals": 7}, {"required_approvals": True}, {"required_approvals": "+1"}, {"required_approvals": "SECRET_BAD_TOKEN"}, {"require_pr": False, "required_approvals": 1}, {"required_checks": "SECRET_BAD_TOKEN"}, {"required_checks": ["test", "code-mower/gate"]}, {"required_checks": [""]}, {"required_checks": [" a "]}, {"required_checks": ["a\nb"]}, {"required_checks": [1]}, {"require_gate": "SECRET_BAD_TOKEN"}):
            issues = [i for i in cfg_mod.validate_config({**base, "branch_protection": bad_bp}) if i.path.startswith("branch_protection")]
            with self.assertRaises(ValueError, msg=repr(bad_bp)) as exc_ctx: cfg_mod.branch_protection_from_config({"branch_protection": bad_bp})  # noqa: E701
            self.assertTrue(len(issues) >= 1 and "SECRET_BAD_TOKEN" not in str(issues) and "SECRET_BAD_TOKEN" not in str(exc_ctx.exception), msg=repr(bad_bp))

    def test_trusted_loader_fails_closed_on_ambiguous_or_legacy_base_config(self) -> None:
        sha = "deadbeef" * 5
        ambig_ls = f"100644 blob {'a' * 40} 30\t.code-mower/policy.yml\n100644 blob {'b' * 40} 30\tcode-mower.yml\n"
        legacy_ls = f"100644 blob {'b' * 40} 30\tcode-mower.yml\n"
        with self.assertRaisesRegex(cfg_mod.ConfigError, "ambiguous base config"):
            cfg_mod.read_trusted_repo_config(Path("."), sha, lambda _r, _a: ambig_ls)
        with self.assertRaisesRegex(cfg_mod.ConfigError, "legacy code-mower.yml is unsupported"):
            cfg_mod.read_trusted_repo_config(Path("."), sha, lambda _r, _a: legacy_ls)
        for ls in (ambig_ls, legacy_ls):
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                loaded = cfg_mod.load_trusted_blocker_severities(Path("."), sha, lambda _r, _a, out=ls: out)
            self.assertEqual(loaded, frozenset({"P0", "P1", "P2"}))

    def test_validate_config_v2_raw_lanes_and_cli_plan_contract(self) -> None:
        import json
        import tempfile
        from contextlib import redirect_stdout
        self.assertEqual(cfg_mod.validate_config({"version": 2, "preset": "team"}), [])
        self.assertTrue(any(i.path == "policy" for i in cfg_mod.validate_config({"version": 2, "preset": "invalid"})))
        base = cfg_mod.load_config(STARTER_CONFIG)
        bad_lane = {**base, "lanes": {**base["lanes"], "codex": {**base["lanes"]["codex"], "informational": True, "merge_authority": True}}}
        self.assertTrue(any(i.path == "lanes.codex" for i in cfg_mod.validate_config(bad_lane)))
        with tempfile.TemporaryDirectory() as tmp:
            pol = Path(tmp) / ".code-mower" / "policy.yml"
            pol.parent.mkdir(parents=True)
            pol.write_text("version: 2\npreset: solo\nlanes: [codex, claude]\ngate_publisher: cloud_app\n", encoding="utf-8")
            out_val, out_json, out_txt = io.StringIO(), io.StringIO(), io.StringIO()
            with redirect_stdout(out_val):
                self.assertEqual(cfg_mod.main([str(pol), "--validate-only"]), 0)
            self.assertIn("Code Mower config OK", out_val.getvalue())
            with redirect_stdout(out_json):
                self.assertEqual(cfg_mod.main([str(pol), "--json"]), 0)
            plan_data = json.loads(out_json.getvalue())
            for key in ("project", "state_dir", "repositories", "lanes", "labels", "required_secrets", "workflows", "profiles", "gate_publisher"):
                self.assertIn(key, plan_data)
            with redirect_stdout(out_txt):
                self.assertEqual(cfg_mod.main([str(pol)]), 0)
            self.assertIn("Code Mower config plan", out_txt.getvalue())
            # Default config resolution rejects ambiguous repos containing both policy.yml and code-mower.yml.
            (Path(tmp) / "code-mower.yml").write_text("version: 1\n", encoding="utf-8")
            from contextlib import chdir
            err_ambig = io.StringIO()
            with chdir(tmp), redirect_stderr(err_ambig):
                self.assertEqual(cfg_mod.main(["--validate-only"]), 1)
            self.assertIn("ambiguous", err_ambig.getvalue())
        # Unsafe review_hygiene.workflow path, invalid tracker, lane credentials/spend, non-mapping profiles, and owner_surface fail validation.
        bad_rh = {**base, "profiles": ["bad"], "lanes": {**base["lanes"], "codex": {**base["lanes"]["codex"], "review_hygiene": {"workflow": "../evil.yml", "token_env": ""}, "spend_policy": "free", "token_env": [""], "token_env_any": [[]]}}}
        rh_paths = {i.path for i in cfg_mod.validate_config(bad_rh)}
        self.assertTrue({"profiles", "lanes.codex.review_hygiene.workflow", "lanes.codex.spend_policy", "lanes.codex.token_env", "lanes.codex.token_env_any"} <= rh_paths)
        bad_jc = {**base, "tracker": {"kind": "jira_cloud", "jira_cloud": {"site_url": "https://x.atlassian.net", "cloud_id": "c", "project_id": "1", "mutations": "bad", "sync": "bad", "status_category_map": "bad"}}}
        self.assertTrue({"tracker.jira_cloud.mutations", "tracker.jira_cloud.sync", "tracker.jira_cloud.status_category_map"} <= {i.path for i in cfg_mod.validate_config(bad_jc)})
        bad_os = {**base, "owner_surface": {"local_audit_runner_labels": ["self-hosted", 123, ""], "weekly_cron": "bad cron", "phase_labels": ["$(evil)"]}}
        self.assertTrue({"owner_surface.local_audit_runner_labels", "owner_surface.weekly_cron", "owner_surface.phase_labels[0]"} <= {i.path for i in cfg_mod.validate_config(bad_os)})

    def test_issue_1652_null_profiles_default_parity_and_trigger_policy_plan(self) -> None:
        import json
        import tempfile
        from contextlib import chdir, redirect_stdout

        base = cfg_mod.load_config(STARTER_CONFIG)
        # (a) Explicit null profiles must fail schema validation, while omitted profiles stays valid.
        null_prof_issues = [i for i in cfg_mod.validate_config({**base, "profiles": None}) if i.path == "profiles"]
        self.assertEqual(len(null_prof_issues), 1)
        self.assertEqual(null_prof_issues[0].message, "must be a mapping")
        omitted_prof = {k: v for k, v in base.items() if k != "profiles"}
        self.assertEqual(cfg_mod.validate_config(omitted_prof), [])

        # (b) Default `config validate` / `config plan` rejects legacy code-mower.yml (parity with read_trusted_repo_config).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy_v1 = root / "code-mower.yml"
            legacy_v1.write_text(STARTER_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            for argv in (["--validate-only"], []):
                err_buf = io.StringIO()
                with chdir(root), redirect_stderr(err_buf):
                    self.assertEqual(cfg_mod.main(argv), 1)
                self.assertIn("legacy code-mower.yml is unsupported in v4.0", err_buf.getvalue())
            # Even v2 YAML placed in legacy code-mower.yml is rejected by default validation (parity with trusted audits).
            legacy_v1.write_text("version: 2\npreset: solo\n", encoding="utf-8")
            err_v2_legacy = io.StringIO()
            with chdir(root), redirect_stderr(err_v2_legacy):
                self.assertEqual(cfg_mod.main(["--validate-only"]), 1)
            self.assertIn("legacy code-mower.yml is unsupported in v4.0", err_v2_legacy.getvalue())
            # Explicit config path still validates and plans starter v1 configs, preserving non-default trigger policies.
            legacy_v1.write_text(STARTER_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            out_explicit = io.StringIO()
            with redirect_stdout(out_explicit):
                self.assertEqual(cfg_mod.main([str(legacy_v1), "--validate-only"]), 0)
            self.assertIn("Code Mower config OK", out_explicit.getvalue())
            # Valid .code-mower/policy.yml passes default validation once legacy file is removed.
            legacy_v1.unlink()
            pol = root / ".code-mower" / "policy.yml"
            pol.parent.mkdir(parents=True)
            pol.write_text("version: 2\npreset: solo\nlanes: [codex, claude]\n", encoding="utf-8")
            out_default = io.StringIO()
            with chdir(root), redirect_stdout(out_default):
                self.assertEqual(cfg_mod.main(["--validate-only"]), 0)
            self.assertIn("Code Mower config OK", out_default.getvalue())

        # (c) `config plan` preserves non-default lane trigger policies while omitting default `label`.
        out_json, out_txt = io.StringIO(), io.StringIO()
        with redirect_stdout(out_json):
            self.assertEqual(cfg_mod.main([str(STARTER_CONFIG), "--json"]), 0)
        plan_data = json.loads(out_json.getvalue())
        self.assertIn("trigger=manual", plan_data["lanes"]["claude_review"]["flags"])
        self.assertNotIn("trigger=", plan_data["lanes"]["antigravity_cli"]["flags"])
        self.assertNotIn("trigger=", plan_data["lanes"]["codex"]["flags"])
        with redirect_stdout(out_txt):
            self.assertEqual(cfg_mod.main([str(STARTER_CONFIG)]), 0)
        self.assertIn("trigger=manual", out_txt.getvalue())
if __name__ == "__main__": unittest.main()  # noqa: E701
