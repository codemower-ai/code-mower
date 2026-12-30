"""Unit tests for extracted github_app.models types, helpers, and re-exports."""

from __future__ import annotations

import unittest

from code_mower import github_app
from code_mower.github_app import models, reconciler
from code_mower.github_app.models import (
    DEFAULT_GATE_OVERRIDE_LABEL,
    ChangedFileMetadata,
    GateEvaluator,
    GateVerdict,
    PullRequestSnapshot,
    _normalize_changed_file_entry,
)
from code_mower.package_manifest import PACKAGE_FILES


class ModelsExtractionTests(unittest.TestCase):
    def test_reexports_and_manifest_registration(self) -> None:
        for name in (
            "ChangedFileMetadata",
            "DEFAULT_GATE_OVERRIDE_LABEL",
            "GateEvaluator",
            "GateVerdict",
            "PullRequestSnapshot",
            "_UNSET_LINE_COUNT",
            "_normalize_changed_file_entry",
        ):
            self.assertIs(getattr(reconciler, name), getattr(models, name))
        self.assertIs(github_app.ChangedFileMetadata, ChangedFileMetadata)
        self.assertIs(github_app.PullRequestSnapshot, PullRequestSnapshot)
        self.assertIs(github_app.GateVerdict, GateVerdict)
        self.assertEqual(DEFAULT_GATE_OVERRIDE_LABEL, "gate:override")
        self.assertIsNotNone(GateEvaluator)
        self.assertIn("src/code_mower/github_app/models.py", {t for _, t, _ in PACKAGE_FILES})

    def test_changed_file_metadata_and_normalization(self) -> None:
        omitted = ChangedFileMetadata("src/a.py")
        self.assertEqual((omitted.additions, omitted.deletions, omitted.has_line_counts), (0, 0, False))
        explicit = ChangedFileMetadata("src/a.py", "modified", 2, 1)
        self.assertTrue(explicit.has_line_counts)
        self.assertEqual(_normalize_changed_file_entry(" src/a.py "), ChangedFileMetadata("src/a.py", has_line_counts=False))
        self.assertIsNone(_normalize_changed_file_entry("   "))
        mapped = _normalize_changed_file_entry(
            {"filename": "src/b.py", "status": "RENAMED", "additions": 3, "deletions": 1, "previous_filename": " src/old.py "}
        )
        self.assertEqual(mapped, ChangedFileMetadata("src/b.py", "renamed", 3, 1, "src/old.py", True))
        tupled = _normalize_changed_file_entry(("src/c.py", "ADDED", 4, 0))
        self.assertEqual(tupled, ChangedFileMetadata("src/c.py", "added", 4, 0, None, True))

    def test_snapshot_defaults_and_verdict_to_dict(self) -> None:
        snap = PullRequestSnapshot("acme/r", 1, 7, "a" * 40, "open", False, "dev", (), "feat", "main", "")
        self.assertEqual(snap.gate_override_label, DEFAULT_GATE_OVERRIDE_LABEL)
        with self.assertRaises(TypeError):
            PullRequestSnapshot("acme/r", 1, 7, "a" * 40, "open", False, "dev", (), "feat", "main", "", "main")  # type: ignore[misc]
        verdict = GateVerdict(
            repo="acme/r",
            pr_number=7,
            head_sha="a" * 40,
            state="success",
            description="ok",
            reasons=("all_clear",),
            pr_budget={"tier": "ok"},
            pr_budget_summary="ok",
            auto_approve={"eligible": True},
        )
        payload = verdict.to_dict()
        self.assertEqual(payload["state"], "success")
        self.assertEqual(payload["reasons"], ["all_clear"])
        self.assertEqual(payload["pr_budget"], {"tier": "ok"})
        self.assertEqual(payload["pr_budget_summary"], "ok")
        self.assertEqual(payload["auto_approve"], {"eligible": True})


if __name__ == "__main__":
    unittest.main()
