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


if __name__ == "__main__":
    unittest.main()
