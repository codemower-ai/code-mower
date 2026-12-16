import tempfile
import unittest
from pathlib import Path
from unittest.mock import ANY, patch

from scripts import smoke_easy_mode as smoke


class EasyModeSmokeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "outputs/smoke-rehearsal.json"
        self.phases = ["red", "fixed", "green"]
        self.report = {
            "ok": True, "transition": "red -> fixed -> green",
            "steps": [{"step": phase, "ok": True} for phase in self.phases],
            "cleanup": {"temp_dir_removed": True},
        }

    def test_rehearsal_command_and_verified_summary(self):
        smoke._write_json(self.path, self.report)
        with patch.object(smoke, "_run", return_value={}) as run:
            summary = smoke.run_smoke(code_mower_bin=Path(__file__), work_dir=self.root)
        run.assert_any_call(
            [__file__, "smoke", "--mode", "local", "--runner", "deterministic", "--json"],
            cwd=self.root / "toy-repo", env=ANY, stdout_path=self.path,
        )
        self.assertEqual(summary["smoke_rehearsal"], {
            "ok": True, "transition": "red -> fixed -> green", "phases": self.phases, "temp_dir_removed": True,
        })

    def test_reject_invalid_rehearsals(self):
        steps = self.report["steps"]
        for changes in (
            {"ok": False}, {"ok": 1}, {"transition": "green"}, {"steps": steps[::-1]},
            {"steps": [*steps[:2], dict(steps[2], ok=False)]}, {"steps": [None]},
            {"cleanup": {"temp_dir_removed": False}}, {"cleanup": None},
        ):
            smoke._write_json(self.path, self.report | changes)
            with self.subTest(changes=changes), self.assertRaises(RuntimeError):
                smoke._verify_local_smoke_report(self.path)
