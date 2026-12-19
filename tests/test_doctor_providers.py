from __future__ import annotations

import copy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from code_mower import config as code_mower_config
from code_mower import next_steps, participants
from code_mower import role_eligibility as roles
from code_mower.devin_readiness import selected_devin_transport
from code_mower.doctor_checks.devin import devin_effective_lanes
from code_mower.doctor_checks.providers import check_lane_runtime
from code_mower.doctor_checks.runner import run_doctor
from code_mower.package_rendering import _render_yaml
from code_mower.provider_capabilities import devin_lane_transport_name


ROOT = Path(__file__).resolve().parents[1]
STARTER = ROOT / "src/code_mower/templates/code-mower.example.yml"
PROVIDER_TEMPLATES = ROOT / "src/code_mower/templates/providers.yml"


def _merge_authority_devin_cli_config(
    *,
    reviewer_policy: dict[str, object] | None = None,
    role_qualification: str | None = None,
) -> dict[str, object]:
    cfg = copy.deepcopy(code_mower_config.load_config(STARTER))
    lane = participants.reference_review_config("devin_cli")
    lane["merge_authority"] = True
    lane["informational"] = False
    lane["review_hygiene"] = {
        "workflow": ".github/workflows/devin-clear-stale.yml",
        "token_env": "GITHUB_TOKEN",
    }
    if role_qualification is not None:
        lane["role_qualification"] = role_qualification
    cfg["lanes"]["devin_cli"] = lane
    cfg["profiles"]["devin_cli_only"] = {
        "description": "Devin CLI only profile",
        "lanes": ["devin_cli"],
    }
    if reviewer_policy is not None:
        cfg["role_policy"] = {"devin": {"reviewer": reviewer_policy}}
    return cfg


def _run_doctor_for_config(cfg: dict[str, object], *, profile: str = "devin_cli_only"):
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        workflow = root / ".github/workflows/devin-clear-stale.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text("name: devin clear stale\n", encoding="utf-8")
        config_path = root / "code-mower.yml"
        config_path.write_text("\n".join(_render_yaml(cfg)) + "\n", encoding="utf-8")
        return run_doctor(
            config_path=config_path,
            provider_templates_path=PROVIDER_TEMPLATES,
            profile=profile,
            adoption_posture="orchestrator-only",
            probe_runtime=False,
            checkout_present=True,
        )


class DoctorProvidersLaneTransportConfigParityTests(unittest.TestCase):
    def test_owner_override_parity_between_config_validation_and_doctor(self) -> None:
        cfg = _merge_authority_devin_cli_config(
            reviewer_policy={"owner_override": True},
        )
        lane = cfg["lanes"]["devin_cli"]

        issues = code_mower_config.validate_config(cfg)
        lane_issues = [issue for issue in issues if issue.path == "lanes.devin_cli"]
        self.assertEqual(len(lane_issues), 1)
        self.assertIn("missing or stale role-specific qualification", lane_issues[0].message)

        checks = check_lane_runtime(
            "devin_cli",
            lane,
            source_lane=lane,
            config=cfg,
            probe_runtime=False,
            http_timeout=1,
            adoption_posture="orchestrator-only",
            check_checkout_files=False,
        )
        capability_check = next(
            check for check in checks if check.name == "provider.capabilities"
        )
        self.assertEqual(capability_check.status, "fail")
        self.assertEqual(capability_check.message, lane_issues[0].message)

        report = _run_doctor_for_config(cfg)
        config_check = next(check for check in report.checks if check.name == "config.validate")
        doctor_cap_check = next(
            check
            for check in report.checks
            if check.name == "provider.capabilities" and check.lane == "devin_cli"
        )
        self.assertEqual(config_check.status, "fail")
        self.assertEqual(doctor_cap_check.status, "fail")
        self.assertEqual(doctor_cap_check.message, lane_issues[0].message)

        # Invalid owner_override combinations in role_policy also match identically,
        # proving doctor evaluates the repository role_policy config rather than ignoring it.
        for bad_policy, expected_fragment in (
            ({"owner_override": "yes"}, "owner_override must be true or false"),
            (
                {"owner_override": True, "qualification": "devin-cli-reviewer-v1"},
                "cannot combine owner_override with qualification",
            ),
        ):
            with self.subTest(bad_policy=bad_policy):
                bad_cfg = _merge_authority_devin_cli_config(reviewer_policy=bad_policy)
                bad_lane = bad_cfg["lanes"]["devin_cli"]
                bad_issues = [
                    issue
                    for issue in code_mower_config.validate_config(bad_cfg)
                    if issue.path == "lanes.devin_cli"
                ]
                self.assertEqual(len(bad_issues), 1)
                self.assertIn(expected_fragment, bad_issues[0].message)

                bad_checks = check_lane_runtime(
                    "devin_cli",
                    bad_lane,
                    source_lane=bad_lane,
                    config=bad_cfg,
                    probe_runtime=False,
                    http_timeout=1,
                    adoption_posture="orchestrator-only",
                    check_checkout_files=False,
                )
                bad_cap_check = next(
                    check for check in bad_checks if check.name == "provider.capabilities"
                )
                self.assertEqual(bad_cap_check.status, "fail")
                self.assertEqual(bad_cap_check.message, bad_issues[0].message)

    def test_role_policy_enabled_false_parity_between_config_validation_and_doctor(
        self,
    ) -> None:
        qualification_id = "devin-cli-reviewer-test-v1"
        record = roles.Qualification(
            "devin",
            "reviewer",
            "devin_cli",
            "local_runner",
            "unrestricted",
            "https://example.test/qualification",
        )
        for lane_qualification in (None, qualification_id):
            with self.subTest(lane_qualification=lane_qualification):
                cfg = _merge_authority_devin_cli_config(
                    reviewer_policy={"enabled": False},
                    role_qualification=lane_qualification,
                )
                lane = cfg["lanes"]["devin_cli"]
                with mock.patch.object(roles, "QUALIFICATIONS", {**roles.QUALIFICATIONS, qualification_id: record}):
                    lane_issues = [
                        issue
                        for issue in code_mower_config.validate_config(cfg)
                        if issue.path == "lanes.devin_cli"
                    ]
                    self.assertEqual(len(lane_issues), 1)
                    self.assertIn("policy disables this role", lane_issues[0].message)

                    checks = check_lane_runtime(
                        "devin_cli",
                        lane,
                        source_lane=lane,
                        config=cfg,
                        probe_runtime=False,
                        http_timeout=1,
                        adoption_posture="orchestrator-only",
                        check_checkout_files=False,
                    )
                    cap_check = next(
                        check for check in checks if check.name == "provider.capabilities"
                    )
                    self.assertEqual(cap_check.status, "fail")
                    self.assertEqual(cap_check.message, lane_issues[0].message)

                    report = _run_doctor_for_config(cfg)
                    doctor_cap = next(
                        check
                        for check in report.checks
                        if check.name == "provider.capabilities" and check.lane == "devin_cli"
                    )
                    self.assertEqual(doctor_cap.status, "fail")
                    self.assertEqual(doctor_cap.message, lane_issues[0].message)

    def test_role_policy_qualification_parity_across_config_doctor_and_devin_helpers(
        self,
    ) -> None:
        qualification_id = "devin-cli-reviewer-test-v1"
        record = roles.Qualification(
            "devin",
            "reviewer",
            "devin_cli",
            "local_runner",
            "unrestricted",
            "https://example.test/qualification",
        )
        cfg = _merge_authority_devin_cli_config(
            reviewer_policy={"qualification": qualification_id},
        )
        lane = cfg["lanes"]["devin_cli"]

        with mock.patch.object(roles, "QUALIFICATIONS", {**roles.QUALIFICATIONS, qualification_id: record}):
            self.assertEqual(code_mower_config.validate_config(cfg), [])

            checks = check_lane_runtime(
                "devin_cli",
                lane,
                source_lane=lane,
                config=cfg,
                probe_runtime=False,
                http_timeout=1,
                adoption_posture="orchestrator-only",
                check_checkout_files=False,
            )
            cap_check = next(
                check for check in checks if check.name == "provider.capabilities"
            )
            self.assertEqual(cap_check.status, "warn")

            report = _run_doctor_for_config(cfg)
            config_check = next(
                check for check in report.checks if check.name == "config.validate"
            )
            doctor_cap = next(
                check
                for check in report.checks
                if check.name == "provider.capabilities" and check.lane == "devin_cli"
            )
            self.assertEqual(config_check.status, "pass")
            self.assertEqual(doctor_cap.status, "warn")

            self.assertEqual(
                devin_lane_transport_name("devin_cli", lane, config=cfg),
                "devin_cli",
            )
            self.assertEqual(
                selected_devin_transport(cfg, lanes=("devin_cli",), profile="devin_cli_only"),
                "devin_cli",
            )
            self.assertEqual(
                devin_effective_lanes((("devin_cli", lane),), "devin_cli", config=cfg),
                (("devin_cli", lane),),
            )
            switched = participants.config_with_transport(
                cfg, "devin", "devin_api_v3", profile="devin_cli_only"
            )
            self.assertEqual(switched["profiles"]["devin_cli_only"]["lanes"], ["devin"])
            steps = next_steps.build_next_steps(
                {
                    "profiles": cfg["profiles"],
                    "provider_templates": cfg["lanes"],
                },
                profile="devin_cli_only",
                config=cfg,
            )
            self.assertTrue(
                any(step["id"] == "devin-readiness" for step in steps["steps"])
            )

            # Narrowing policy qualification that disagrees with lane.role_qualification
            # must fail identically in both config validation and doctor.
            narrowed_cfg = _merge_authority_devin_cli_config(
                reviewer_policy={"qualification": "revoked-record"},
                role_qualification=qualification_id,
            )
            narrowed_lane = narrowed_cfg["lanes"]["devin_cli"]
            narrowed_issues = [
                issue
                for issue in code_mower_config.validate_config(narrowed_cfg)
                if issue.path == "lanes.devin_cli"
            ]
            self.assertEqual(len(narrowed_issues), 1)
            narrowed_checks = check_lane_runtime(
                "devin_cli",
                narrowed_lane,
                source_lane=narrowed_lane,
                config=narrowed_cfg,
                probe_runtime=False,
                http_timeout=1,
                adoption_posture="orchestrator-only",
                check_checkout_files=False,
            )
            narrowed_cap = next(
                check for check in narrowed_checks if check.name == "provider.capabilities"
            )
            self.assertEqual(narrowed_cap.status, "fail")
            self.assertEqual(narrowed_cap.message, narrowed_issues[0].message)


if __name__ == "__main__":
    unittest.main()
