from __future__ import annotations

import unittest
from pathlib import Path

from code_mower import fleet_legacy_scan
from code_mower.github_app import gate_evaluator

ROOT = Path(__file__).resolve().parents[1]
RETIRED_PATHS = (
    ROOT / ".github/workflows/antigravity-shadow-audit.yml",
    ROOT / "tools/antigravity_shadow_helper.py",
    ROOT / "tools/run_antigravity_audit_pr.sh",
)


class AntigravityShadowWorkflowRetirementTests(unittest.TestCase):
    def test_antigravity_shadow_workflow_and_helpers_are_retired(self) -> None:
        for retired in RETIRED_PATHS:
            with self.subTest(path=str(retired.relative_to(ROOT))):
                self.assertFalse(retired.exists(), f"retired shadow artifact still exists: {retired}")
                self.assertFalse(retired.is_symlink(), f"retired shadow symlink still exists: {retired}")

    def test_legacy_fleet_and_gate_detectors_still_flag_antigravity_shadow_workflow(self) -> None:
        self.assertIn("antigravity-shadow-audit.yml", fleet_legacy_scan._LEGACY_MANAGED_WORKFLOW_NAMES)
        self.assertIsNotNone(
            gate_evaluator._INTERNAL_HOUSEKEEPING_WORKFLOW_RE.match(
                ".github/workflows/antigravity-shadow-audit.yml"
            )
        )


if __name__ == "__main__":
    unittest.main()
