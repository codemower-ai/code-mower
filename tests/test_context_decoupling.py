"""Tests verifying live context routing and preparation are decoupled from work_orders."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from code_mower import cli, context_command, context_work_order, work_orders
from code_mower.context_contract import ContextError

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
TESTS_DIR = REPO_ROOT / "tests"


def _run_fresh_python(snippet: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(SRC_DIR), str(TESTS_DIR)])}
    return subprocess.run(
        [sys.executable, "-c", snippet],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False,
    )


class ContextDecouplingTests(unittest.TestCase):
    def test_cli_context_and_module_imports_never_load_work_orders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "private"
            state_dir.mkdir(mode=0o700)
            cases = (
                (["context", "--help"], 0),
                (["context", "status", "--connection", "example", "--state-dir", str(state_dir), "--json"], 1),
                (["context", "doctor", "--connection", "example", "--state-dir", str(state_dir), "--json"], 0),
            )
            for argv, expected_rc in cases:
                with self.subTest(argv=argv):
                    result = _run_fresh_python(
                        "import contextlib, io, json, sys\n"
                        "from code_mower import cli, context_prepare, context_work_order\n"
                        "buf = io.StringIO()\n"
                        "try:\n"
                        f"    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf): rc = cli.main({argv!r})\n"
                        "except SystemExit as exc:\n"
                        "    rc = exc.code\n"
                        "print(json.dumps({'rc': rc, 'wo': 'code_mower.work_orders' in sys.modules, 'cmd': 'code_mower.context_command' in sys.modules}))\n"
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    payload = json.loads(result.stdout)
                    self.assertEqual((payload["rc"], payload["wo"], payload["cmd"]), (expected_rc, False, True))

    @unittest.skipUnless(os.name == "posix", "private context needs POSIX protections")
    def test_context_prepare_runs_end_to_end_without_importing_work_orders(self) -> None:
        result = _run_fresh_python(
            "import json, sys, tempfile\n"
            "from pathlib import Path\n"
            "from code_mower import context_prepare, context_session\n"
            "from code_mower.context_connections import connect\n"
            "from code_mower.context_store import ContextStore\n"
            "from test_context_connections import MemoryVault\n"
            "from test_context_packets import RetrievalBackend\n"
            "from test_context_prepare import session_value\n"
            "from test_coworker_retrieval import POLICY\n"
            "with tempfile.TemporaryDirectory() as tmp:\n"
            "    root = Path(tmp).resolve(); repo = root / 'repo'; (repo / '.git').mkdir(parents=True)\n"
            "    private = root / 'private'; assoc = context_session.association_store(private)\n"
            "    store = ContextStore(private, vault=MemoryVault()); backend = RetrievalBackend()\n"
            "    connect(store, 'example', {'principal': 'one@example.invalid', 'workspace': 'example',\n"
            "        'repositories': ['owner/repo'], 'recipients': ['codex:orchestrator', 'codex:builder', 'claude:reviewer']}, backend=backend)\n"
            "    rec = context_session.create(assoc, session_value(), work_item='ITEM-1', policy={**POLICY, 'required': True})\n"
            "    r1, c1 = context_prepare.prepare(assoc, rec, repo_root=repo, context_root=private, packet_store=store, backend=backend)\n"
            "    saved = context_session.read(assoc, rec['session_id'])\n"
            "    r2, c2 = context_prepare.prepare(assoc, saved, repo_root=repo, context_root=private, packet_store=store, backend=backend)\n"
            "    print(json.dumps({'c1': c1, 's1': r1['status'], 'c2': c2, 'reused': r2['reused'], 'wo': 'code_mower.work_orders' in sys.modules}))\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload, {"c1": 0, "s1": "prepared", "c2": 0, "reused": True, "wo": False})

    def test_context_work_order_matches_legacy_output_and_context_add_stays_compatible(self) -> None:
        self.assertEqual(context_work_order.WORK_ORDER_SCHEMA, work_orders.WORK_ORDER_SCHEMA)
        with tempfile.TemporaryDirectory() as tmp:
            left_out = Path(tmp) / "left" / "session.md"
            right_out = Path(tmp) / "right" / "session.md"
            kwargs = {
                "title": "Bounded fix", "repo": "owner/repo",
                "source_text": "Implement one bounded fix and verify with unit tests.",
                "role_lenses": ("implementation",), "review_lanes": ("claude_audit",),
                "source": {"type": "guided_context_session", "repo": "owner/repo", "builder": "codex"},
                "context_packet": "a" * 32,
            }
            with (
                mock.patch.object(context_work_order, "_utc_now", return_value="2026-01-01T00:00:00+00:00"),
                mock.patch.object(work_orders, "_utc_now", return_value="2026-01-01T00:00:00+00:00"),
            ):
                left = context_work_order.draft_work_order(output=left_out, **kwargs)
                right = work_orders.draft_work_order(output=right_out, **kwargs)
            self.assertEqual(left_out.read_text(encoding="utf-8"), right_out.read_text(encoding="utf-8"))
            self.assertEqual(left["schema"], right["schema"])
            self.assertEqual(left["context_packet"], right["context_packet"])
            self.assertEqual(
                context_work_order.build_work_order_cloud_event(left),
                work_orders.build_work_order_cloud_event(left),
            )
            with self.assertRaises(ContextError):
                context_work_order.draft_work_order(output=Path(tmp) / "bad.md", **{**kwargs, "context_packet": "../escape.json"})
            self.assertFalse((Path(tmp) / "bad.md").exists())
            doc = Path(tmp) / "notes.md"
            doc.write_text("# Planning notes\n", encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["context", "add", "--external", str(doc), "--output-dir", str(Path(tmp) / "ext"), "--json"])
            self.assertEqual((rc, json.loads(buf.getvalue())["entry_count"]), (0, 1))
        with self.assertRaises(ValueError):
            context_work_order.validate_work_order_source_text("TODO")
        with mock.patch.object(context_command, "context_main", return_value=19) as mocked:
            self.assertEqual(work_orders.context_main(["status"]), 19)
        mocked.assert_called_once_with(["status"])


if __name__ == "__main__":
    unittest.main()
