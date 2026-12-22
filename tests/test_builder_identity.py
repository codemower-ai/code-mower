import unittest

from code_mower import config as code_mower_config
from code_mower import init as code_mower_init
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

    def test_config_validation_rejects_malformed_builder_identity(self) -> None:
        cfg = dict(
            code_mower_config.load_config(
                code_mower_init._resolve_config_path("code-mower.example.yml")
            )
        )
        cfg["merge_authority_excludes_author"] = "yes"
        cfg["builder_identity"] = {"unknown": {"builder:codex": "codex"}}

        issues = code_mower_config.validate_config(cfg)

        self.assertTrue(
            any(issue.path == "merge_authority_excludes_author" for issue in issues)
        )
        self.assertTrue(any(issue.path == "builder_identity.unknown" for issue in issues))

    def test_config_validation_checks_agent_pr_identity_sections(self) -> None:
        cfg = dict(
            code_mower_config.load_config(
                code_mower_init._resolve_config_path("code-mower.example.yml")
            )
        )
        cfg["builder_identity"] = {
            "branch_prefixes": {"cursor/": "bad lane"},
            "fix_round_mentions": {"bad lane": ""},
        }

        issues = code_mower_config.validate_config(cfg)

        self.assertTrue(
            any(issue.path == "builder_identity.branch_prefixes.cursor/" for issue in issues)
        )
        self.assertTrue(
            any(issue.path == "builder_identity.fix_round_mentions.bad lane" for issue in issues)
        )

    def test_config_validation_checks_owner_surface_token_names(self) -> None:
        cfg = dict(
            code_mower_config.load_config(
                code_mower_init._resolve_config_path("code-mower.example.yml")
            )
        )
        cfg["owner_surface"] = {
            "dispatch_token_env": "BAD TOKEN",
            "dispatch_token_expires_var": "1_BAD",
            "local_audit_runner_enabled_var": "BAD ENABLED VAR",
            "builder_wip_cap": "unlimited",
            "lane_runner_trusted_authors": ["owner", ""],
        }

        issues = code_mower_config.validate_config(cfg)

        self.assertTrue(any(issue.path == "owner_surface.dispatch_token_env" for issue in issues))
        self.assertTrue(
            any(issue.path == "owner_surface.dispatch_token_expires_var" for issue in issues)
        )
        self.assertTrue(
            any(
                issue.path == "owner_surface.local_audit_runner_enabled_var"
                for issue in issues
            )
        )
        self.assertTrue(any(issue.path == "owner_surface.builder_wip_cap" for issue in issues))
        self.assertTrue(
            any(
                issue.path == "owner_surface.lane_runner_trusted_authors[1]"
                for issue in issues
            )
        )

    def test_config_validation_checks_decision_authorities(self) -> None:
        cfg = dict(
            code_mower_config.load_config(
                code_mower_init._resolve_config_path("code-mower.example.yml")
            )
        )
        cfg["decisions"] = {"authorities": "owner", "unexpected": []}

        issues = code_mower_config.validate_config(cfg)

        self.assertTrue(any(issue.path == "decisions.authorities" for issue in issues))
        self.assertTrue(any(issue.path == "decisions.unexpected" for issue in issues))


if __name__ == "__main__":
    unittest.main()
