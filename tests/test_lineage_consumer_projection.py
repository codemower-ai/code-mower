"""Owning rows E/F: status, controller, and Board lineage projection."""
import subprocess
import unittest

from code_mower import board, controller, lane_status
from lineage_consumer_fixtures import HEAD, REPO, complete_pr, policy
from test_controller import _config, _options


class ProjectionConsumers(unittest.TestCase):
    def test_pivot_through_actual_status_controller_and_board(self):
        cfg = _config()
        cfg["builder_identity"] = policy()["builder_identity"]
        calls = []

        def gh(args):
            calls.append(args)
            if args[:2] == ["pr", "list"]:
                return [
                    {
                        "number": 42,
                        "headRefName": "codex/topic",
                        "headRefOid": HEAD,
                        "author": {"login": "human"},
                        "labels": [{"name": "builder:claude"}],
                        "mergeStateStatus": "CLEAN",
                        "statusCheckRollup": [],
                    }
                ]
            if args[0] == "api":
                if "/commits?" in args[1]:
                    return [{"sha": HEAD, "commit": {"message": "fixture"}}]
                return []
            return []

        report = lane_status.collect_status(
            repo=REPO,
            gh_json_runner=gh,
            lineage_config=cfg,
            command_runner=lambda args: subprocess.CompletedProcess(args, 0, "", ""),
        )
        pr = report["remote"]["pull_requests"][0]
        self.assertEqual(pr["lineage"]["status"], "conflict")
        self.assertIsNone(pr["lineage"]["current_writer"])
        evaluated = controller.evaluate_controller_report(
            status_report=report,
            ready_issues={"available": True, "errors": [], "issues": []},
            config=cfg,
            options=_options(),
        )
        decision = evaluated["decision"]
        self.assertFalse(decision["would_mutate"])
        self.assertEqual(decision["stop_condition"], "lineage_unresolved")
        projected = board._supervised_decision_payload(decision)
        self.assertIsNone(projected["lineage"]["current_writer"])
        self.assertLessEqual(sum(args[0] == "api" for args in calls), 9)

    def test_status_global_budget_retains_unknown_targets(self):
        config = policy()
        calls = []

        def gh(args):
            if args[:2] == ["pr", "list"]:
                return [
                    {
                        "number": i,
                        "headRefName": "codex/topic",
                        "headRefOid": HEAD,
                        "author": {"login": "human"},
                        "labels": [{"name": "builder:codex"}],
                        "statusCheckRollup": [],
                    }
                    for i in range(1, 11)
                ]
            if args[0] == "api":
                calls.append(args)
                import re

                match = re.search(r"issues/(\d+)/comments\?per_page=\d+&page=(\d+)", args[1])
                assert match
                pr_number, page = map(int, match.groups())
                return [
                    {
                        "id": pr_number * 100_000 + page * 100 + index,
                        "user": {"login": "someone"},
                        "body": "ordinary",
                    }
                    for index in range(100)
                ]
            return []

        report = lane_status.collect_status(
            repo=REPO,
            gh_json_runner=gh,
            lineage_config=config,
            command_runner=lambda args: subprocess.CompletedProcess(args, 0, "", ""),
        )
        self.assertEqual(len(report["remote"]["pull_requests"]), 10)
        self.assertEqual(len(calls), 64)
        self.assertTrue(all(p["lineage"]["status"] == "unknown" for p in report["remote"]["pull_requests"]))
        self.assertTrue(all(p["lineage"]["current_writer"] is None for p in report["remote"]["pull_requests"]))

    def test_custom_prefix_and_no_contract_pass_status_controller_board(self):
        for branch, prefixes, writer, reviewer in (
            ("feature/cx-topic", None, "codex", "claude"),
            ("codex/topic", {}, "claude", "codex"),
        ):
            cfg = _config()
            cfg["builder_identity"] = policy(prefixes)["builder_identity"]
            labels = [f"builder:{writer}", f"{reviewer}-audit-done"]
            pr = complete_pr(branch=branch, labels=labels)

            def gh(args, branch=branch, pr=pr):
                if args[:2] == ["pr", "list"]:
                    return [
                        {
                            "number": 42,
                            "headRefName": branch,
                            "headRefOid": HEAD,
                            "author": {"login": "human"},
                            "labels": pr["labels"],
                            "isDraft": False,
                            "mergeStateStatus": "CLEAN",
                            "statusCheckRollup": [
                                {
                                    "__typename": "CheckRun",
                                    "name": "Code Mower Gate",
                                    "status": "COMPLETED",
                                    "conclusion": "SUCCESS",
                                }
                            ],
                        }
                    ]
                if args[0] == "api" and "/commits?" in args[1]:
                    return [{"sha": HEAD, "commit": {"message": "fixture"}}]
                return []

            report = lane_status.collect_status(
                repo=REPO,
                gh_json_runner=gh,
                lineage_config=cfg,
                command_runner=lambda args: subprocess.CompletedProcess(args, 0, "", ""),
            )
            lineage = report["remote"]["pull_requests"][0]["lineage"]
            self.assertEqual(lineage["status"], "ready")
            self.assertEqual(lineage["current_writer"], writer)
            self.assertIn(reviewer, lineage["admitted_reviewers"])
            self.assertNotIn(writer, lineage["admitted_reviewers"])
            evaluated = controller.evaluate_controller_report(
                status_report=report,
                ready_issues={"available": True, "errors": [], "issues": []},
                config=cfg,
                options=_options(),
            )
            decision = evaluated["decision"]
            self.assertEqual(decision["decision_state"], "ready_to_merge", decision)
            self.assertFalse(decision["would_mutate"])
            projected = board._supervised_decision_payload(decision)
            self.assertEqual(projected["lineage"]["status"], "ready")
            self.assertEqual(projected["lineage"]["current_writer"], writer)
            self.assertFalse(projected["would_mutate"])
