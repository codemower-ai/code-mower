"""Regression tests for CODE_MOWER_BUILDER commit trailer parsing (#1229)."""
from __future__ import annotations

from pathlib import Path
import unittest

from code_mower.builder_lineage import ContractError, commit_builder_lanes, extract_commit_builder_trailers

ROOT = Path(__file__).resolve().parents[1]


class BuilderLineageTrailerTests(unittest.TestCase):
    def test_standard_and_devin_separated_trailer_blocks(self) -> None:
        std = "feat: check\n\nBody.\n\nCODE_MOWER_BUILDER:codex\nCo-Authored-By: Alice <a@example.invalid>"
        self.assertEqual(extract_commit_builder_trailers(std), ("codex",))
        self.assertEqual(commit_builder_lanes([std]), frozenset({"codex"}))

        for trailing in (
            "Co-Authored-By: Devin AI <devin@example.invalid>",
            "Signed-off-by: Alice <alice@example.invalid>",
            "Reviewed-by: Bob <bob@example.invalid>",
            "Acked-by: Carol <carol@example.invalid>",
            "Tested-by: Dan <dan@example.invalid>",
            "Change-Id: I1234567890abcdef",
            "Helped-by: Eve <eve@example.invalid>",
            "Co-Authored-By: Devin AI <devin@example.invalid>\n\nSigned-off-by: Alice <alice@example.invalid>",
        ):
            with self.subTest(trailing=trailing):
                msg = f"fix: separated\n\nBody.\n\nCODE_MOWER_BUILDER:devin\n\n{trailing}"
                self.assertEqual(extract_commit_builder_trailers(msg), ("devin",))
                self.assertEqual(commit_builder_lanes([msg]), frozenset({"devin"}))

    def test_separated_dual_builder_folded_and_empty_fail_closed(self) -> None:
        dual = "fix: handoff\n\nCODE_MOWER_BUILDER:codex\n\nCODE_MOWER_BUILDER:claude\n\nCo-Authored-By: Bot <b@example.invalid>"
        self.assertEqual(extract_commit_builder_trailers(dual), ("codex", "claude"))
        self.assertEqual(commit_builder_lanes([dual]), frozenset({"codex", "claude"}))

        folded = "fix: folded\n\nCODE_MOWER_BUILDER:\n  devin\n\nCo-Authored-By: Devin AI <d@example.invalid>"
        self.assertEqual(extract_commit_builder_trailers(folded), ("devin",))

        empty_sep = "fix: empty\n\nCODE_MOWER_BUILDER:\n\nCo-Authored-By: Devin AI <d@example.invalid>"
        self.assertEqual(extract_commit_builder_trailers(empty_sep), ("",))
        with self.assertRaises(ContractError):
            commit_builder_lanes([empty_sep])

    def test_non_trailer_body_mentions_rejected_and_mirror_identical(self) -> None:
        for msg in (
            "feat: notes\n\nCODE_MOWER_BUILDER:claude\n\nMore prose.\n\nCo-Authored-By: Bot <b@example.invalid>",
            "feat: example\n\nNote: see below\nCODE_MOWER_BUILDER:claude\n\nCo-Authored-By: Bot <b@example.invalid>",
            "CODE_MOWER_BUILDER:devin\n\nCo-Authored-By: Devin AI <d@example.invalid>",
            "feat: trailing prose\n\nCODE_MOWER_BUILDER:codex\n\nTrailing note without key.",
        ):
            with self.subTest(msg=msg):
                self.assertEqual(extract_commit_builder_trailers(msg), ())
        self.assertEqual(
            (ROOT / "src/code_mower/builder_lineage.py").read_bytes(),
            (ROOT / "tools/builder_lineage.py").read_bytes(),
        )


if __name__ == "__main__":
    unittest.main()
