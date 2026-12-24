import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from code_mower.doctor_checks import github, github_actions_cost as cost

GATE = ".github/workflows/code-mower-gate.yml"


class ActionsCostTests(unittest.TestCase):
    def sample(self, runs, private=False, **kwargs):
        with patch.object(cost, "_github_api_json", return_value=({"workflow_runs": runs}, {})):
            return cost._check_actions_cost_sample(
                gh_path="gh", slug="owner/repo", private=private, http_timeout=1, sample_limit=10, **kwargs
            )

    def test_setup_forwards_checkout_and_configured_publisher(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        repos = [{"slug": "owner/repo"}, {"slug": "owner/other-repo"}]
        config = {"repositories": repos, "gate": {"publisher": "cloud_app"}}
        self.enterContext(patch("shutil.which", return_value="gh"))
        self.enterContext(patch("subprocess.run", return_value=CompletedProcess([], 0, "")))
        sample = self.enterContext(patch.object(github, "_check_actions_cost_sample"))
        github.check_github_setup(config=config, lanes=[], http_timeout=1, repo_root=root, checkout_repo_slug="owner/repo")
        self.assertEqual([call.kwargs["repo_root"] for call in sample.call_args_list], [root, None])
        self.assertEqual(sample.call_args_list[0].kwargs["gate_publisher"], "cloud_app")

    def test_cloud_app_with_and_without_runs(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / GATE).parent.mkdir(parents=True)
        other = ".github/workflows/weekly-status.YAML"
        for name in (GATE, other, ".github/workflows/ci.yml"):
            (root / name).touch()
        (root / ".github/workflows/hosted-bridge.yml").symlink_to(__file__)
        for runs in ([], [{"path": GATE.replace("gate", "GATE")}]):
            check = self.sample(runs, repo_root=root, gate_publisher=" Cloud_App ")
            info = check.detail["lever3_zero_workflow"]
            self.assertEqual((check.status, info["gate_publisher"]), ("warn", "cloud_app"))
            self.assertEqual(info["recommended_mode"], "zero_workflow")
            self.assertEqual(info["recommended_profile"], "active_pr_ops")
            self.assertEqual(info["removable_workflows"], [GATE, other])
            self.assertEqual(info["removable_workflow_count"], 2)
            self.assertIn(f"Lever-3 removable workflows: {GATE}", check.message)
            self.assertIn("Hosted Cloud App zero_workflow mode with active_pr_ops", check.remediation)
        (root / GATE).unlink()
        check = self.sample([{"path": GATE}], repo_root=root, gate_publisher="cloud_app")
        self.assertEqual(check.detail["lever3_zero_workflow"]["removable_workflows"], [other])

    def test_private_sample_preserves_other_warnings(self):
        run = {"path": GATE}
        self.assertEqual(self.sample([run], private=True).status, "warn")
        check = self.sample([dict(run, event="schedule")] * 5, private=True)
        for text in (GATE, "metadata", "scheduled"):
            self.assertIn(text, check.message)
        for text in ("workflow_dispatch", "zero_workflow"):
            self.assertIn(text, check.remediation)

    def test_public_or_clean(self):
        for check in (self.sample([{"path": GATE}]), self.sample([], private=True, gate_publisher="cloud_app")):
            self.assertEqual(check.status, "pass")
            self.assertIsNone(check.detail["lever3_zero_workflow"]["recommendation"])

    def test_reject_noncanonical_runs(self):
        runs = [{"path": GATE.replace("workflows/", folder)} for folder in ("workflows/../", "workflows/sub/", "")]
        self.assertEqual(cost.find_lever3_obsolete_workflows(workflow_runs=runs), [])
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / ".github" / "workflows").mkdir(parents=True)
        with patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
            self.assertEqual(cost.find_lever3_obsolete_workflows(repo_root=root, workflow_runs=[{"path": GATE}]), [])
