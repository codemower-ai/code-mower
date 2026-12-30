"""Local Devin CLI builder lane documentation, provenance, and process discovery (#745)."""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

from code_mower import builder_runs as code_mower_builder_runs
from code_mower import lane_status


ROOT = Path(__file__).resolve().parents[1]


class DevinLaneDocTests(unittest.TestCase):
    def test_devin_lane_doc_states_permission_posture_and_privacy_rules(self) -> None:
        text = (ROOT / "docs/lanes/devin.md").read_text(encoding="utf-8")
        self.assertIn("builder:devin", text)
        self.assertIn("--sandbox", text)
        self.assertIn("--permission-mode autonomous", text)
        self.assertNotIn("dangerous permission mode", text)
        self.assertIn("OS sandbox", text)
        self.assertIn("shell commands only", text.lower())
        self.assertIn("--export", text)
        self.assertIn("single-writer", text.lower())
        self.assertIn("needs-owner", text)


class DevinBuilderProvenanceInferenceTests(unittest.TestCase):
    def test_branch_prefix_infers_local_devin_cli_builder(self) -> None:
        # A devin/ branch with no hosted-bot author signal is the local Mac
        # lane runner's own provenance identity: devin_cli/devin_cli, never
        # the hosted devin/devin_cloud identity.
        metadata = code_mower_builder_runs.PullRequestMetadata(
            repo="owner/repo",
            number="12",
            url="https://github.com/owner/repo/pull/12",
            author="someone",
            branch="devin/issue-12-fix",
            body="",
        )
        inference = code_mower_builder_runs.infer_builder_from_pr(metadata)
        self.assertIsNotNone(inference)
        assert inference is not None
        self.assertEqual(inference.provider, "devin_cli")
        self.assertEqual(inference.executor, "devin_cli")

    def test_devin_bot_author_infers_hosted_devin_builder(self) -> None:
        # The hosted Devin GitHub bot author is a stronger, high-confidence
        # signal than any branch prefix and must resolve to hosted Devin
        # (provider "devin"), never the local devin_cli identity.
        metadata = code_mower_builder_runs.PullRequestMetadata(
            repo="owner/repo",
            number="12",
            url="https://github.com/owner/repo/pull/12",
            author="devin-ai-integration[bot]",
            branch="some-other-branch",
            body="",
        )
        inference = code_mower_builder_runs.infer_builder_from_pr(metadata)
        self.assertIsNotNone(inference)
        assert inference is not None
        self.assertEqual(inference.provider, "devin")
        self.assertEqual(inference.executor, "devin")

    def test_devin_bot_author_wins_over_devin_branch_prefix(self) -> None:
        # Even when a PR happens to use a devin/ branch name, a hosted bot
        # author is the stronger marker and must still win: hosted identity,
        # not the local-CLI default that the branch prefix alone would imply.
        metadata = code_mower_builder_runs.PullRequestMetadata(
            repo="owner/repo",
            number="12",
            url="https://github.com/owner/repo/pull/12",
            author="devin-ai-integration[bot]",
            branch="devin/issue-12-fix",
            body="",
        )
        inference = code_mower_builder_runs.infer_builder_from_pr(metadata)
        self.assertIsNotNone(inference)
        assert inference is not None
        self.assertEqual(inference.provider, "devin")
        self.assertEqual(inference.executor, "devin")


class DevinLaneStatusProcessDiscoveryTests(unittest.TestCase):
    def test_collect_lane_processes_identifies_devin_without_exposing_prompt_path(
        self,
    ) -> None:
        ps_output = (
            "4242 /usr/local/bin/devin --print --prompt-file /tmp/prompt.tmp "
            "--respect-workspace-trust false --sandbox --permission-mode autonomous\n"
        )

        def fake_command_runner(args):
            if args[:1] == ["ps"] and "-axo" in args:
                return subprocess.CompletedProcess(args, 0, stdout=ps_output, stderr="")
            if args[:1] == ["lsof"]:
                return subprocess.CompletedProcess(
                    args, 0, stdout="n/tmp/lanes/devin/owner__repo\n", stderr=""
                )
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="")

        report = lane_status.collect_lane_processes(fake_command_runner)

        self.assertTrue(report["available"])
        self.assertEqual(len(report["processes"]), 1)
        process = report["processes"][0]
        self.assertEqual(process["provider"], "devin")
        self.assertEqual(process["process"], "devin")
        self.assertNotIn("prompt", str(process).lower())
        self.assertNotIn(".md", str(process))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
