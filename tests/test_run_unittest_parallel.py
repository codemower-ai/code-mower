from __future__ import annotations

import contextlib
import importlib.util
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "run_unittest_parallel.py"
SPEC = importlib.util.spec_from_file_location("run_unittest_parallel", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
runner = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = runner
SPEC.loader.exec_module(runner)


def _run_main(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = runner.main(argv)
    return rc, out.getvalue(), err.getvalue()


class RunUnittestParallelTests(unittest.TestCase):
    def test_passes_and_reports_counts_and_timings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "test_a.py").write_text(
                "import unittest\nclass A(unittest.TestCase):\n"
                "  def test_1(self): self.assertEqual(1, 1)\n  def test_2(self): self.assertTrue(True)\n",
                encoding="utf-8",
            )
            (root / "test_b.py").write_text("def test_fn(): assert True\n", encoding="utf-8")
            (root / "testCamelCase.py").write_text(
                "import unittest\nclass C(unittest.TestCase):\n  def test_3(self): self.assertTrue(True)\n",
                encoding="utf-8",
            )
            rc, out, err = _run_main(["-s", str(root), "-j", "2", "--top", "2"])
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("Slowest 2 test modules:", out)
        self.assertIn("Ran 3 tests across 3 modules", out)
        self.assertIn(": OK", out)

    def test_nested_same_basename_modules_run_once_each(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "runs.log"
            for rel, tag in (("test_dup.py", "top"), ("pkg/test_dup.py", "nested")):
                target = root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.parent != root:
                    (target.parent / "__init__.py").write_text('"""Nested test package."""\n', encoding="utf-8")
                target.write_text(
                    f"import unittest\nclass T(unittest.TestCase):\n"
                    f"  def test_mark(self):\n"
                    f"    with open({str(log)!r}, 'a', encoding='utf-8') as fh: fh.write({tag + chr(10)!r})\n",
                    encoding="utf-8",
                )
            rc, out, err = _run_main(["-s", str(root), "-j", "2"])
            recorded = sorted(log.read_text(encoding="utf-8").splitlines())
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("Ran 2 tests across 2 modules", out)
        self.assertEqual(recorded, ["nested", "top"])

    def test_serial_phase_runs_strictly_after_parallel_pool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock_file = root / "serial.lock"
            for name in ("test_p1.py", "test_p2.py"):
                marker = root / f"{name}.active"
                (root / name).write_text(
                    "import pathlib, time, unittest\nclass P(unittest.TestCase):\n  def test_par(self):\n"
                    f"    m = pathlib.Path({str(marker)!r})\n    m.write_text('1')\n"
                    "    try:\n      time.sleep(0.15)\n    finally:\n      m.unlink()\n",
                    encoding="utf-8",
                )
            serial_body = (
                "import os, pathlib, time, unittest\nclass S(unittest.TestCase):\n  def test_ser(self):\n"
                f"    self.assertEqual(list(pathlib.Path({str(root)!r}).glob('*.active')), [])\n"
                f"    fd = os.open({str(lock_file)!r}, os.O_CREAT | os.O_EXCL | os.O_WRONLY)\n"
                f"    try:\n      os.close(fd)\n      time.sleep(0.08)\n"
                f"    finally:\n      os.unlink({str(lock_file)!r})\n"
            )
            (root / "test_s1.py").write_text(serial_body, encoding="utf-8")
            (root / "test_s2.py").write_text(serial_body, encoding="utf-8")
            with mock.patch.object(runner, "SERIAL_MODULES", frozenset({"test_s1.py", "test_s2.py"})):
                rc, out, err = _run_main(["-s", str(root), "-j", "4"])
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("Ran 4 tests across 4 modules", out)

    def test_fails_closed_on_non_empty_package_init(self) -> None:
        for init_body in (
            "import unittest\nclass P(unittest.TestCase):\n  def test_in_init(self): pass\n",
            "def load_tests(loader, tests, pattern):\n  return tests\n",
        ):
            with self.subTest(init_body=init_body.splitlines()[0]):
                with tempfile.TemporaryDirectory() as tmp:
                    pkg = Path(tmp) / "pkg"
                    pkg.mkdir()
                    (pkg / "__init__.py").write_text(init_body, encoding="utf-8")
                    (pkg / "test_ok.py").write_text(
                        "import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n",
                        encoding="utf-8",
                    )
                    rc, _, err = _run_main(["-s", tmp, "-j", "2"])
                self.assertEqual(rc, 1)
                self.assertIn("unsupported non-empty package __init__.py", err)
                self.assertIn("pkg/__init__.py", err)

    def test_aggregates_skipped_expected_failure_and_unexpected_success_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "test_one.py").write_text(
                "import unittest\nclass One(unittest.TestCase):\n"
                "  def test_ok(self): self.assertTrue(True)\n"
                "  @unittest.skip('s1')\n  def test_s1(self): pass\n"
                "  @unittest.skip('s2')\n  def test_s2(self): pass\n",
                encoding="utf-8",
            )
            (root / "test_two.py").write_text(
                "import unittest\nclass Two(unittest.TestCase):\n"
                "  @unittest.skip('s3')\n  def test_s3(self): pass\n"
                "  @unittest.expectedFailure\n  def test_xfail(self): self.fail('expected')\n",
                encoding="utf-8",
            )
            rc, out, err = _run_main(["-s", str(root), "-j", "2"])
            self.assertEqual(rc, 0, msg=err)
            self.assertIn(": OK (skipped=3, expected failures=1)", out)
            (root / "test_three.py").write_text(
                "import unittest\nclass Three(unittest.TestCase):\n"
                "  @unittest.expectedFailure\n  def test_xpass(self): pass\n",
                encoding="utf-8",
            )
            rc_fail, out_fail, _ = _run_main(["-s", str(root), "-j", "2"])
        self.assertEqual(rc_fail, 1)
        self.assertIn("FAILED (1 module(s) failed, skipped=3, expected failures=1, unexpected successes=1)", out_fail)

    def test_module_level_skip_test_records_skip_and_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "test_mod_skip.py").write_text(
                "import unittest\nraise unittest.SkipTest('optional dep missing')\n",
                encoding="utf-8",
            )
            rc, out, err = _run_main(["-s", str(root), "-j", "1"])
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("Ran 1 tests across 1 modules", out)
        self.assertIn(": OK (skipped=1)", out)

    def test_setup_module_and_setup_class_errors_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "test_bad_mod.py").write_text(
                "import unittest\ndef setUpModule(): raise RuntimeError('mod boom')\n"
                "class M(unittest.TestCase):\n  def test_never(self): pass\n",
                encoding="utf-8",
            )
            (root / "test_bad_cls.py").write_text(
                "import unittest\nclass C(unittest.TestCase):\n"
                "  @classmethod\n  def setUpClass(cls): raise RuntimeError('cls boom')\n"
                "  def test_never(self): pass\n",
                encoding="utf-8",
            )
            rc, out, err = _run_main(["-s", str(root), "-j", "2"])
        self.assertEqual(rc, 1)
        self.assertIn("FAIL: test_bad_mod.py (exit code 1)", err)
        self.assertIn("FAIL: test_bad_cls.py (exit code 1)", err)
        self.assertIn("mod boom", err)
        self.assertIn("cls boom", err)
        self.assertIn("FAILED (2 module(s) failed)", out)

    def test_forwards_discovery_pattern_to_load_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seen = root / "pattern.txt"
            (root / "custom_hook.py").write_text(
                "import unittest\nclass H(unittest.TestCase):\n  def test_ok(self): pass\n"
                "def load_tests(loader, tests, pattern):\n"
                f"  with open({str(seen)!r}, 'w', encoding='utf-8') as fh: fh.write(str(pattern))\n"
                "  return tests\n",
                encoding="utf-8",
            )
            rc, out, err = _run_main(["-s", str(root), "-p", "custom_*.py", "-j", "1"])
            recorded = seen.read_text(encoding="utf-8")
        self.assertEqual(rc, 0, msg=err)
        self.assertEqual(recorded, "custom_*.py")
        self.assertIn("Ran 1 tests across 1 modules", out)

    def test_disables_python_colors_in_worker_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "test_env.py").write_text(
                "import os, unittest\nclass E(unittest.TestCase):\n"
                "  def test_no_color(self):\n"
                "    self.assertEqual(os.environ.get('PYTHON_COLORS'), '0')\n"
                "    self.assertEqual(os.environ.get('NO_COLOR'), '1')\n",
                encoding="utf-8",
            )
            with mock.patch.dict("os.environ", {"PYTHON_COLORS": "1"}, clear=False):
                rc, out, err = _run_main(["-s", str(root), "-j", "1"])
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("Ran 1 tests across 1 modules", out)

    def test_fails_closed_when_package_shadows_test_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "test_shadow.py").write_text(
                "import unittest\nclass S(unittest.TestCase):\n  def test_ok(self): pass\n",
                encoding="utf-8",
            )
            pkg = root / "test_shadow"
            pkg.mkdir()
            (pkg / "__init__.py").write_text("", encoding="utf-8")
            rc, _, err = _run_main(["-s", str(root), "-j", "1"])
        self.assertEqual(rc, 1)
        self.assertIn("FAIL: test_shadow.py (exit code 1)", err)
        self.assertIn("ImportError", err)

    def test_worker_tempdir_is_isolated_and_short_on_long_posix_tmpdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seen = root / "tmpdirs.log"
            for name in ("test_t1.py", "test_t2.py"):
                (root / name).write_text(
                    "import os, unittest\nclass T(unittest.TestCase):\n  def test_tmp(self):\n"
                    f"    with open({str(seen)!r}, 'a', encoding='utf-8') as fh:\n"
                    "      fh.write(os.environ['TMPDIR'] + '\\n')\n",
                    encoding="utf-8",
                )
            with mock.patch.object(runner.tempfile, "gettempdir", return_value="/var/folders/long/path/that/exceeds/twenty/T"):
                rc, _, err = _run_main(["-s", str(root), "-j", "2"])
            tmpdirs = seen.read_text(encoding="utf-8").splitlines()
        self.assertEqual(rc, 0, msg=err)
        self.assertEqual(len(tmpdirs), 2)
        self.assertEqual(len(set(tmpdirs)), 2)
        if runner.os.name == "posix" and runner.os.path.isdir("/tmp"):
            self.assertTrue(all(len(path) < 32 for path in tmpdirs), msg=tmpdirs)

    def test_propagates_failure_and_import_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "test_bad.py").write_text(
                "import unittest\nclass B(unittest.TestCase):\n  def test_f(self): self.assertEqual(1, 2)\n",
                encoding="utf-8",
            )
            (root / "test_broken.py").write_text("import nonexistent_mod_1190\n", encoding="utf-8")
            rc, out, err = _run_main(["-s", str(root), "-j", "2"])
        self.assertEqual(rc, 1)
        self.assertIn("FAIL: test_bad.py (exit code 1)", err)
        self.assertIn("FAIL: test_broken.py (exit code 1)", err)
        self.assertIn("ModuleNotFoundError", err)
        self.assertIn("FAILED (2 module(s) failed)", out)

    def test_fails_closed_on_empty_or_zero_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rc_empty, _, err_empty = _run_main(["-s", tmp, "-j", "1"])
            (Path(tmp) / "test_only_empty.py").write_text("VALUE = 1\n", encoding="utf-8")
            rc_zero, _, err_zero = _run_main(["-s", tmp, "-j", "1"])
        self.assertEqual((rc_empty, rc_zero), (1, 1))
        self.assertIn("no test modules matched", err_empty)
        self.assertIn("0 unittest cases executed", err_zero)

    def test_modules_flag_runs_selected_subset_and_fails_closed_on_invalid_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("test_a.py", "test_b.py"):
                (root / name).write_text(
                    "import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n",
                    encoding="utf-8",
                )
            rc, out, err = _run_main(["-s", str(root), "-j", "1", "--modules", "test_a.py"])
            self.assertEqual(rc, 0, msg=err)
            self.assertIn("Ran 1 tests across 1 modules", out)
            rc_bad, _, err_bad = _run_main(["-s", str(root), "-j", "1", "--modules", "../escape.py"])
            self.assertEqual(rc_bad, 1)
            self.assertIn("test module not found", err_bad)

    def test_exclude_prefix_filters_modules_and_preserves_default_when_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("test_acp_client.py", "test_jira_cloud.py", "test_core.py"):
                (root / name).write_text(
                    "import unittest\nclass T(unittest.TestCase):\n  def test_ok(self): pass\n",
                    encoding="utf-8",
                )
            rc_default, out_default, err_default = _run_main(["-s", str(root), "-j", "2"])
            self.assertEqual(rc_default, 0, msg=err_default)
            self.assertIn("Ran 3 tests across 3 modules", out_default)
            self.assertNotIn("Excluded ", out_default)

            rc_empty, out_empty, err_empty = _run_main(["-s", str(root), "-j", "2", "--exclude-prefix", ""])
            self.assertEqual(rc_empty, 0, msg=err_empty)
            self.assertIn("Ran 3 tests across 3 modules", out_empty)
            self.assertNotIn("Excluded ", out_empty)

            rc_bare, out_bare, err_bare = _run_main(["-s", str(root), "--exclude-prefix", "-j", "2"])
            self.assertEqual(rc_bare, 0, msg=err_bare)
            self.assertIn("Ran 3 tests across 3 modules", out_bare)
            self.assertNotIn("Excluded ", out_bare)

            rc_multi, out_multi, err_multi = _run_main(
                ["-s", str(root), "-j", "2", "--exclude-prefix", "test_acp", "test_jira"]
            )
            self.assertEqual(rc_multi, 0, msg=err_multi)
            self.assertIn("Excluded 2 test module(s) matching prefixes: test_acp, test_jira", out_multi)
            self.assertIn("Ran 1 tests across 1 modules", out_multi)

            rc_quoted, out_quoted, err_quoted = _run_main(
                ["-s", str(root), "-j", "2", "--exclude-prefix", "test_acp test_jira"]
            )
            self.assertEqual(rc_quoted, 0, msg=err_quoted)
            self.assertIn("Excluded 2 test module(s) matching prefixes: test_acp, test_jira", out_quoted)
            self.assertIn("Ran 1 tests across 1 modules", out_quoted)

            rc_bad, _, err_bad = _run_main(["-s", str(root), "-j", "1", "--exclude-prefix", "../evil"])
            self.assertEqual(rc_bad, 1)
            self.assertIn("invalid --exclude-prefix token", err_bad)

            rc_conflict, _, err_conflict = _run_main(
                ["-s", str(root), "-j", "1", "--modules", "test_core.py", "--exclude-prefix", "test_acp"]
            )
            self.assertEqual(rc_conflict, 1)
            self.assertIn("cannot be combined with --modules", err_conflict)

            rc_all, _, err_all = _run_main(["-s", str(root), "-j", "1", "--exclude-prefix", "test_"])
            self.assertEqual(rc_all, 1)
            self.assertIn("were excluded by --exclude-prefix", err_all)


if __name__ == "__main__":
    unittest.main()
