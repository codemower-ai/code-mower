"""Focused tests for audit.blocker_severities config schema and helpers (#1238)."""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stderr
from dataclasses import dataclass
from pathlib import Path

from code_mower import config as cfg_mod

STARTER_CONFIG = Path(__file__).resolve().parents[1] / "src" / "code_mower" / "templates" / "code-mower.example.yml"


@dataclass(frozen=True)
class _Verdict:
    verdict: str
    p0_count: int = 0; p1_count: int = 0; p2_count: int = 1; p3_count: int = 0  # noqa: E702
    mismatch_note: str = ""; policy_profile: str | None = None; blocker_severities: frozenset[str] | None = None  # noqa: E702


class BlockerSeveritiesConfigTests(unittest.TestCase):
    def test_validation_formatting_and_rejections(self) -> None:
        base = cfg_mod.load_config(STARTER_CONFIG)
        self.assertEqual((cfg_mod.validate_config(base), cfg_mod.configured_blocker_severities(base), cfg_mod.parse_blocker_severities(None)), ([], None, frozenset({"P0", "P1", "P2"})))
        self.assertEqual((cfg_mod.format_blocker_policy(["P0", "P1"]), cfg_mod.format_blocker_policy(None)), ("any P0/P1 -> BLOCKED", "any P0/P1/P2 -> BLOCKED"))
        for raw, exp in ((["P0", "P1"], {"P0", "P1"}), (["p1", "p0"], {"P0", "P1"}), (["P0", "P1", "P2"], {"P0", "P1", "P2"})):
            cfg = {**base, "audit": {**base.get("audit", {}), "blocker_severities": raw}}
            self.assertEqual((cfg_mod.validate_config(cfg), cfg_mod.configured_blocker_severities(cfg)), ([], frozenset(exp)))
        for bad in ([], ["P0"], ["P1"], ["P0", "P2"], ["P1", "P2"], ["P0", "P1", "P3"], ["P0", "P1", "P2", "P3"], ["P0", "P1", "SECRET_BAD_TOKEN"], ["P0", 1], "P0,P1", None, 123, True, {}):
            cfg = {**base, "audit": {**base.get("audit", {}), "blocker_severities": bad}}
            issues = [i for i in cfg_mod.validate_config(cfg) if i.path == "audit.blocker_severities"]
            self.assertTrue(len(issues) == 1 and "SECRET_BAD_TOKEN" not in issues[0].message, msg=repr(bad))
            with self.assertRaises(ValueError, msg=repr(bad)) as val_ctx:
                cfg_mod.configured_blocker_severities(cfg)
            self.assertNotIn("SECRET_BAD_TOKEN", str(val_ctx.exception))
        self.assertEqual(cfg_mod.parse_blocker_severities("P0,P1", allow_csv=True), frozenset({"P0", "P1"}))
        for bad_csv in ("", "P0", "P0,P1,P3", "P0,SECRET_BAD_TOKEN", "P0,,P1"):
            with self.assertRaises(ValueError, msg=repr(bad_csv)) as exc_ctx:
                cfg_mod.parse_blocker_severities(bad_csv, allow_csv=True)
            self.assertNotIn("SECRET_BAD_TOKEN", str(exc_ctx.exception))

    def test_trusted_loader_fail_closed_critical_paths_and_combined_apply(self) -> None:
        sha, ok_ls = "deadbeef" * 5, f"100644 blob {'a' * 40} 42\tcode-mower.yml\n"
        self.assertIsNone(cfg_mod.load_trusted_blocker_severities(Path("."), sha, lambda _r, _a: ""))
        self.assertIsNone(cfg_mod.load_trusted_blocker_severities(Path("."), sha, lambda _r, a: ok_ls if a[0] == "ls-tree" else "version: 1\n"))
        oversized_ls = f"100644 blob {'a' * 40} {cfg_mod.MAX_TRUSTED_CONFIG_BYTES + 1}\tcode-mower.yml\n"
        for bad_git in (
            lambda _r, _a: (_ for _ in ()).throw(RuntimeError("git failed")),
            lambda _r, a: oversized_ls if a[0] == "ls-tree" else (_ for _ in ()).throw(AssertionError("show ran")),
            lambda _r, a: f"120000 blob {'a' * 40} 10\tcode-mower.yml\n" if a[0] == "ls-tree" else (_ for _ in ()).throw(AssertionError("show ran")),
            lambda _r, a: ok_ls if a[0] == "ls-tree" else (_ for _ in ()).throw(RuntimeError("show failed")),
            lambda _r, a: ok_ls if a[0] == "ls-tree" else ": bad\n",
            lambda _r, a: ok_ls if a[0] == "ls-tree" else "audit:\n  blocker_severities: [P0, SECRET_BAD_TOKEN]\n",
            lambda _r, a: ok_ls if a[0] == "ls-tree" else "audit:\n  policy_profile: SECRET_BAD_TOKEN\n  blocker_severities: [P0, P1]\n",
        ):
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                loaded = cfg_mod.load_trusted_blocker_severities(Path("."), sha, bad_git)
            self.assertTrue("SECRET_BAD_TOKEN" not in err_buf.getvalue() and "failing closed to P0/P1/P2" in err_buf.getvalue())
            self.assertEqual((loaded, cfg_mod.resolve_effective_blocker_severities(loaded, cfg_mod.policy_profiles.resolve_policy_profile("solo"))[1]), (frozenset({"P0", "P1", "P2"}), frozenset({"P0", "P1", "P2"})))
        for cfg_text in ("audit:\n  policy_profile: regulated\n  blocker_severities: [P0, P1]\n", "audit:\n  policy_profile: regulated\n"):
            t_b, t_p = cfg_mod.load_trusted_audit_policy(Path("."), sha, lambda _r, a, c=cfg_text: ok_ls if a[0] == "ls-tree" else c)
            m_b, m_p = cfg_mod.merge_trusted_audit_policy(None, None, t_b, t_p)
            self.assertEqual((t_b, t_p, cfg_mod.resolve_live_blocker_policy(m_p, {"docs/": "solo"}, m_b, ("docs/readme.md",))[1]), (frozenset({"P0", "P1", "P2"}), "regulated", frozenset({"P0", "P1", "P2"})))
        t_team_b, t_team_p = cfg_mod.load_trusted_audit_policy(Path("."), sha, lambda _r, a: ok_ls if a[0] == "ls-tree" else "audit:\n  policy_profile: team\n")
        self.assertEqual((t_team_b, t_team_p, cfg_mod.resolve_live_blocker_policy(t_team_p, {"docs/": "solo"}, t_team_b, ("docs/readme.md",))[1], cfg_mod.resolve_live_blocker_policy(None, {}, frozenset({"P0", "P1"}), ("src/app.py",))[1]), (None, "team", frozenset({"P0", "P1"}), frozenset({"P0", "P1"})))
        for crit in ((".github/workflows/ci.yml",), ("auth/jwt.py",), None, ()):
            res, eff, _ = cfg_mod.resolve_live_blocker_policy(None, {}, frozenset({"P0", "P1"}), crit)
            self.assertEqual((res.profile.name if res else None, eff), ("regulated", frozenset({"P0", "P1", "P2"})))
        bv, pv = cfg_mod.apply_blocker_severities_to_verdict(_Verdict("BLOCKED"), frozenset({"P0", "P1", "P2"}), policy_profile="solo"), cfg_mod.apply_blocker_severities_to_verdict(_Verdict("PASS"), frozenset({"P0", "P1", "P2"}), policy_profile="solo")
        self.assertTrue((bv.verdict, bv.mismatch_note, cfg_mod.format_verdict_policy_note(bv)) == ("BLOCKED", "", "(blocker policy: any P0/P1/P2 -> BLOCKED)") and pv.verdict == "BLOCKED" and "declared pass" in pv.mismatch_note)


if __name__ == "__main__":
    unittest.main()
