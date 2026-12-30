import unittest

from code_mower.audit_labeler_lib import (
    author_exclusion_reason,
    builder_identity_matches,
)


CURRENT_SHA = "a" * 40


class BuilderIdentityTests(unittest.TestCase):
    def test_identity_mapping_resolves_labels_and_authors(self) -> None:
        mapping = {
            "enabled": True,
            "labels": {"builder:codex": "codex"},
            "authors": {"claude[bot]": "claude"},
            "trailers": {"CODE_MOWER_BUILDER:grok-bot": "grok-bot"},
        }

        matches = builder_identity_matches(
            labels=["builder:codex"],
            author="claude[bot]",
            text="<!-- CODE_MOWER_BUILDER: grok-bot -->",
            config=mapping,
        )

        self.assertEqual(matches, ("codex", "claude"))
        self.assertIn(
            "excluded",
            author_exclusion_reason(
                lane_name="claude",
                labels=[],
                author="claude[bot]",
                text="",
                config=mapping,
            ),
        )

    def test_pr_body_trailer_does_not_create_builder_identity(self) -> None:
        mapping = {
            "enabled": True,
            "labels": {},
            "authors": {},
            "trailers": {"CODE_MOWER_BUILDER:codex": "codex"},
        }

        matches = builder_identity_matches(
            labels=[],
            author="drive-by-user",
            text="<!-- CODE_MOWER_BUILDER: codex -->",
            config=mapping,
        )

        self.assertEqual(matches, ())


if __name__ == "__main__":
    unittest.main()
