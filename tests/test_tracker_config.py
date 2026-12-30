from __future__ import annotations

import unittest

from code_mower import config as code_mower_config
from code_mower import init as code_mower_init


def _base_config() -> dict[str, object]:
    return dict(
        code_mower_config.load_config(
            code_mower_init._resolve_config_path("code-mower.example.yml")
        )
    )


class TrackerConfigTests(unittest.TestCase):
    def test_valid_and_invalid_tracker_blocks(self) -> None:
        base = _base_config()
        self.assertEqual(code_mower_config.validate_config(base), [])
        valid_jc = {
            **base,
            "tracker": {
                "kind": "jira_cloud",
                "jira_cloud": {
                    "site_url": "https://example.atlassian.net",
                    "cloud_id": "11111111-2222-3333-4444-555555555555",
                    "project_id": "10001",
                    "project_key": "ABC",
                    "status_category_map": {"new": ["10000"], "done": ["10002"]},
                    "field_mappings": {"lifecycle_category": "status"},
                    "mutations": {"writes_enabled": False, "allowed_operations": []},
                    "sync": {"trusted_pr_authors": ["trusted-builder", "cursor[bot]"]},
                },
            },
        }
        self.assertEqual(code_mower_config.validate_config(valid_jc), [])
        bad_jc = {
            **base,
            "tracker": {
                "kind": "jira_cloud",
                "jira_cloud": {
                    "site_url": "http://insecure.example",
                    "cloud_id": "",
                    "project_id": "",
                    "jql": "a\nb",
                    "field_mappings": {"description": "customfield_1"},
                    "mutations": {"writes_enabled": "yes", "allowed_operations": ["delete"]},
                    "sync": {"trusted_pr_authors": ["not a login"], "trust_everyone": True},
                },
            },
        }
        paths = {i.path for i in code_mower_config.validate_config(bad_jc)}
        self.assertTrue({
            "tracker.jira_cloud.site_url",
            "tracker.jira_cloud.cloud_id",
            "tracker.jira_cloud.project_id",
            "tracker.jira_cloud.jql",
            "tracker.jira_cloud.field_mappings.description",
            "tracker.jira_cloud.mutations.writes_enabled",
            "tracker.jira_cloud.mutations.allowed_operations[0]",
            "tracker.jira_cloud.sync.trust_everyone",
            "tracker.jira_cloud.sync.trusted_pr_authors[0]",
        } <= paths)


if __name__ == "__main__":
    unittest.main()
