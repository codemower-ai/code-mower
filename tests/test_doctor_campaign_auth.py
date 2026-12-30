"""Tests for bounded campaign authentication readiness probes."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from code_mower.doctor_checks.campaign_auth import (
    CAMPAIGN_INTENT_ACTIVE,
    CAMPAIGN_INTENT_EXPLICIT,
    CAMPAIGN_INTENT_NONE,
    campaign_auth_keyring_required,
    campaign_auth_logged_out_exit_codes,
    campaign_auth_logged_out_markers,
    campaign_auth_probe_args,
    headless_linux_host,
    resolve_campaign_intent,
)
from code_mower.provider_registry import REFERENCE_PROVIDERS


CODEX_CONFIG = {
    "lanes": {
        "codex": {
            "provider_config": {
                "campaign_adapter_argv": ["{command}", "qualify", "--output", "{output}"],
                "campaign_adapter_timeout_seconds": 60,
            }
        }
    }
}


def _store_campaign(repo_root: Path, status: str) -> None:
    """Write one minimal stored campaign under the repository's campaign dir."""
    from code_mower.release_campaigns import (
        CAMPAIGN_SCHEMA,
        default_campaigns_dir,
        save_campaign,
    )

    save_campaign(
        {
            "schema": CAMPAIGN_SCHEMA,
            "campaign_id": f"c-{status}",
            "status": status,
            "release_tag": "v1.0.0",
            "package_spec": "code-mower==1.0.0",
            "providers": [],
        },
        default_campaigns_dir(repo_root),
    )


class CampaignAuthUnitTests(unittest.TestCase):
    def test_only_codex_and_devin_cli_declare_a_campaign_auth_probe(self) -> None:
        probed = {
            lane_id
            for lane_id, lane in REFERENCE_PROVIDERS.items()
            if campaign_auth_probe_args(lane)
        }
        self.assertEqual(probed, {"codex", "devin_cli"})
        self.assertEqual(
            campaign_auth_probe_args(REFERENCE_PROVIDERS["codex"]),
            ("login", "status"),
        )
        self.assertEqual(
            campaign_auth_probe_args(REFERENCE_PROVIDERS["devin_cli"]),
            ("auth", "status"),
        )

    def test_codex_declares_a_bounded_logged_out_signature(self) -> None:
        lane = REFERENCE_PROVIDERS["codex"]
        capability_only = REFERENCE_PROVIDERS["claude_audit"]
        self.assertEqual(campaign_auth_logged_out_exit_codes(lane), (1,))
        self.assertEqual(
            campaign_auth_logged_out_markers(lane),
            ("not logged in", "not authenticated"),
        )
        self.assertEqual(campaign_auth_logged_out_exit_codes(capability_only), ())
        self.assertEqual(campaign_auth_logged_out_markers(capability_only), ())

    def test_resolve_campaign_intent_priority_and_non_mapping_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _store_campaign(Path(tmp), "blocked")
            intent = resolve_campaign_intent(
                config=CODEX_CONFIG, repo_root=Path(tmp), explicit=True
            )
            self.assertEqual(intent.reason, CAMPAIGN_INTENT_EXPLICIT)
            self.assertTrue(intent.requested)
            self.assertEqual(intent.configured_providers, ("codex",))
            self.assertEqual(intent.active_campaigns, 1)
            scoped_explicit = resolve_campaign_intent(
                config=CODEX_CONFIG,
                repo_root=Path(tmp),
                explicit=True,
                providers=(),
            )
            self.assertEqual(scoped_explicit.reason, CAMPAIGN_INTENT_EXPLICIT)
            self.assertEqual(scoped_explicit.configured_providers, ())
            scoped_active = resolve_campaign_intent(
                config=CODEX_CONFIG,
                repo_root=Path(tmp),
                providers=(),
            )
            self.assertEqual(scoped_active.reason, CAMPAIGN_INTENT_ACTIVE)
            self.assertEqual(scoped_active.configured_providers, ())
            self.assertEqual(
                resolve_campaign_intent(config=None, repo_root=Path(tmp)).reason,
                CAMPAIGN_INTENT_ACTIVE,
            )
        self.assertEqual(
            resolve_campaign_intent(config=None, repo_root=None).reason,
            CAMPAIGN_INTENT_NONE,
        )

    def test_headless_linux_detection_is_platform_and_session_bound(self) -> None:
        self.assertTrue(headless_linux_host({}, platform="linux"))
        self.assertFalse(headless_linux_host({"DISPLAY": ":0"}, platform="linux"))
        self.assertFalse(
            headless_linux_host({"WAYLAND_DISPLAY": "wayland-0"}, platform="linux")
        )
        self.assertFalse(headless_linux_host({}, platform="darwin"))
        self.assertFalse(headless_linux_host({}, platform="win32"))

    def test_codex_declares_keyring_requirement_and_claude_does_not(self) -> None:
        self.assertTrue(campaign_auth_keyring_required(REFERENCE_PROVIDERS["codex"]))
        self.assertFalse(
            campaign_auth_keyring_required(REFERENCE_PROVIDERS["claude_audit"])
        )


if __name__ == "__main__":
    unittest.main()
