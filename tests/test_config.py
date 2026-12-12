"""Focused tests for audit.blocker_severities config schema and helpers (#1238)."""

from __future__ import annotations

import unittest
from pathlib import Path

from code_mower import config as code_mower_config

STARTER_CONFIG = Path(__file__).resolve().parents[1] / "src" / "code_mower" / "templates" / "code-mower.example.yml"


class BlockerSeveritiesConfigTests(unittest.TestCase):
    def test_accepts_valid_blocker_severities_and_formats_policy(self) -> None:
        base = code_mower_config.load_config(STARTER_CONFIG)
        self.assertEqual(code_mower_config.validate_config(base), [])
        self.assertIsNone(code_mower_config.configured_blocker_severities(base))
        self.assertEqual(code_mower_config.parse_blocker_severities(None), frozenset({"P0", "P1", "P2"}))
        self.assertEqual(code_mower_config.format_blocker_policy(["P0", "P1"]), "any P0/P1 -> BLOCKED")
        self.assertEqual(code_mower_config.format_blocker_policy(None), "any P0/P1/P2 -> BLOCKED")
        for raw, expected in ((["P0", "P1"], {"P0", "P1"}), (["p1", "p0"], {"P0", "P1"}), (["P0", "P1", "P2"], {"P0", "P1", "P2"})):
            cfg = {**base, "audit": {**base.get("audit", {}), "blocker_severities": raw}}
            self.assertEqual(code_mower_config.validate_config(cfg), [], msg=repr(raw))
            self.assertEqual(code_mower_config.configured_blocker_severities(cfg), frozenset(expected))

    def test_rejects_missing_p0_p1_p3_unknown_and_non_list(self) -> None:
        base = code_mower_config.load_config(STARTER_CONFIG)
        for bad in ([], ["P0"], ["P1"], ["P0", "P2"], ["P1", "P2"], ["P0", "P1", "P3"], ["P0", "P1", "P2", "P3"], ["P0", "P1", "P4"], ["P0", 1], "P0,P1", None, 123, True, {}):
            cfg = {**base, "audit": {**base.get("audit", {}), "blocker_severities": bad}}
            self.assertEqual(len([i for i in code_mower_config.validate_config(cfg) if i.path == "audit.blocker_severities"]), 1, msg=repr(bad))
            with self.assertRaises(ValueError, msg=repr(bad)):
                code_mower_config.configured_blocker_severities(cfg)
        self.assertEqual(code_mower_config.parse_blocker_severities("P0,P1", allow_csv=True), frozenset({"P0", "P1"}))
        for bad_csv in ("", "P0", "P0,P1,P3", "P0,P4", "P0,,P1"):
            with self.assertRaises(ValueError, msg=repr(bad_csv)):
                code_mower_config.parse_blocker_severities(bad_csv, allow_csv=True)

    def test_trusted_loader_fails_closed_and_combined_apply_avoids_false_mismatch(self) -> None:
        from dataclasses import dataclass

        sha = "deadbeef" * 5
        # Confirmed absent file or omitted key returns None (allowing solo).
        self.assertIsNone(code_mower_config.load_trusted_blocker_severities(Path("."), sha, lambda _r, _a: ""))
        self.assertIsNone(code_mower_config.load_trusted_blocker_severities(Path("."), sha, lambda _r, a: "code-mower.yml\n" if a[0] == "ls-tree" else "version: 1\n"))
        # Failed git ls-tree, failed git show, invalid YAML, or invalid severities all fail closed to P0/P1/P2.
        def _raise(_r: Path, _a: list[str]) -> str:
            raise RuntimeError("git failed")
        for bad_git in (
            _raise,
            lambda _r, a: "code-mower.yml\n" if a[0] == "ls-tree" else (_ for _ in ()).throw(RuntimeError("show failed")),
            lambda _r, a: "code-mower.yml\n" if a[0] == "ls-tree" else ": bad\n",
            lambda _r, a: "code-mower.yml\n" if a[0] == "ls-tree" else "audit:\n  blocker_severities: [P0]\n",
            lambda _r, a: "code-mower.yml\n" if a[0] == "ls-tree" else "audit:\n  policy_profile: bogus\n  blocker_severities: [P0, P1]\n",
        ):
            loaded = code_mower_config.load_trusted_blocker_severities(Path("."), sha, bad_git)
            self.assertEqual(loaded, frozenset({"P0", "P1", "P2"}))
            _, eff = code_mower_config.resolve_effective_blocker_severities(loaded, code_mower_config.policy_profiles.resolve_policy_profile("solo"))
            self.assertEqual(eff, frozenset({"P0", "P1", "P2"}))

        # Trusted policy_profile: regulated preserves P2 floor with/without blocker_severities or looser path rules.
        for cfg_text in ("audit:\n  policy_profile: regulated\n  blocker_severities: [P0, P1]\n", "audit:\n  policy_profile: regulated\n"):
            t_b, t_p = code_mower_config.load_trusted_audit_policy(Path("."), sha, lambda _r, a, c=cfg_text: "code-mower.yml\n" if a[0] == "ls-tree" else c)
            self.assertEqual((t_b, t_p), (frozenset({"P0", "P1", "P2"}), "regulated"))
            m_b, m_p = code_mower_config.merge_trusted_audit_policy(None, None, t_b, t_p)
            _, eff_doc, upd_doc = code_mower_config.resolve_live_blocker_policy(m_p, {"docs/": "solo"}, m_b, ("docs/readme.md",))
            self.assertEqual((eff_doc, upd_doc), (frozenset({"P0", "P1", "P2"}), frozenset({"P0", "P1", "P2"})))
        # Advisory [P0, P1] promotes critical/missing paths to P0/P1/P2 while keeping ordinary paths P0/P1.
        self.assertEqual(code_mower_config.resolve_live_blocker_policy(None, {}, frozenset({"P0", "P1"}), ("src/app.py",))[1], frozenset({"P0", "P1"}))
        for crit_paths in ((".github/workflows/ci.yml",), ("auth/jwt.py",), None, ()):
            self.assertEqual(code_mower_config.resolve_live_blocker_policy(None, {}, frozenset({"P0", "P1"}), crit_paths)[1], frozenset({"P0", "P1", "P2"}))

        @dataclass(frozen=True)
        class _Verdict:
            verdict: str
            p0_count: int = 0
            p1_count: int = 0
            p2_count: int = 1
            p3_count: int = 0
            mismatch_note: str = ""
            policy_profile: str | None = None
            blocker_severities: frozenset[str] | None = None

        blocked_v = code_mower_config.apply_blocker_severities_to_verdict(_Verdict("BLOCKED"), frozenset({"P0", "P1", "P2"}), policy_profile="solo")
        self.assertEqual((blocked_v.verdict, blocked_v.mismatch_note), ("BLOCKED", ""))
        self.assertEqual(code_mower_config.format_verdict_policy_note(blocked_v), "(blocker policy: any P0/P1/P2 -> BLOCKED)")
        pass_v = code_mower_config.apply_blocker_severities_to_verdict(_Verdict("PASS"), frozenset({"P0", "P1", "P2"}), policy_profile="solo")
        self.assertEqual(pass_v.verdict, "BLOCKED")
        self.assertIn("declared pass", pass_v.mismatch_note)


if __name__ == "__main__":
    unittest.main()
