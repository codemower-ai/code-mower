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
        sha, ok_ls, big_ls = "deadbeef" * 5, f"100644 blob {'a' * 40} 42\tcode-mower.yml\n", f"100644 blob {'a' * 40} {cfg_mod.MAX_TRUSTED_CONFIG_BYTES + 1}\tcode-mower.yml\n"
        self.assertEqual((cfg_mod.load_trusted_blocker_severities(Path("."), sha, lambda _r, _a: ""), cfg_mod.load_trusted_blocker_severities(Path("."), sha, lambda _r, a: ok_ls if a[0] == "ls-tree" else "version: 1\n")), (None, None))
        for bad_git in (
            lambda _r, _a: (_ for _ in ()).throw(RuntimeError("git failed")),
            *[lambda _r, a, ls=ls: ls if a[0] == "ls-tree" else (_ for _ in ()).throw(AssertionError("show ran")) for ls in (big_ls, f"120000 blob {'a' * 40} 10\tcode-mower.yml\n")],
            lambda _r, a: ok_ls if a[0] == "ls-tree" else (_ for _ in ()).throw(RuntimeError("show failed")),
            *[lambda _r, a, txt=txt: ok_ls if a[0] == "ls-tree" else txt for txt in (": bad\n", "audit:\n  blocker_severities: [P0, SECRET_BAD_TOKEN]\n", "audit:\n  policy_profile: SECRET_BAD_TOKEN\n  blocker_severities: [P0, P1]\n")],
        ):
            err_buf = io.StringIO(); loaded = None  # noqa: E702
            with redirect_stderr(err_buf): loaded = cfg_mod.load_trusted_blocker_severities(Path("."), sha, bad_git)  # noqa: E701
            self.assertTrue("SECRET_BAD_TOKEN" not in err_buf.getvalue() and "failing closed to P0/P1/P2" in err_buf.getvalue() and (loaded, cfg_mod.resolve_effective_blocker_severities(loaded, cfg_mod.policy_profiles.resolve_policy_profile("solo"))[1]) == (frozenset({"P0", "P1", "P2"}), frozenset({"P0", "P1", "P2"})))
        for cfg_text, exp_p in (("audit:\n  policy_profile: regulated\n  blocker_severities: [P0, P1]\n", "regulated"), ("audit:\n  policy_profile: regulated\n", "regulated"), ("audit:\n  policy_profile: team\n", "team")):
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
if __name__ == "__main__": unittest.main()  # noqa: E701
