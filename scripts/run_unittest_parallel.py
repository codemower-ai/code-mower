#!/usr/bin/env python3
"""Run unittest modules concurrently across isolated worker subprocesses."""

from __future__ import annotations

import argparse
import ast
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
import contextlib
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

RAN_TESTS_RE = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)
STATUS_LINE_RE = re.compile(r"^(OK|NO TESTS RAN|FAILED)(?: \(([^)]+)\))?$", re.MULTILINE)
DETAIL_KEYS = ("skipped", "expected failures", "unexpected successes")
DETAIL_ITEM_RE = re.compile(r"\b(skipped|expected failures|unexpected successes)=(\d+)\b")
EXCLUDE_PREFIX_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
MODULE_RUNNER = """\
import importlib, pathlib, sys, unittest
sys.path.insert(0, sys.argv[1])
try:
    mod = importlib.import_module(sys.argv[2])
except unittest.SkipTest as exc:
    reason = str(exc)
    class _SkippedModule(unittest.TestCase):
        def test_module_skipped(self):
            self.skipTest(reason)
    suite = unittest.TestSuite([_SkippedModule("test_module_skipped")])
else:
    expected = pathlib.Path(sys.argv[4]).resolve()
    actual = getattr(mod, "__file__", None)
    if not actual or pathlib.Path(actual).resolve() != expected:
        raise ImportError(
            f"imported {sys.argv[2]!r} from {actual!r}, expected {str(expected)!r}"
        )
    suite = unittest.defaultTestLoader.loadTestsFromModule(mod, pattern=sys.argv[3])
res = unittest.TextTestRunner(verbosity=1).run(suite)
raise SystemExit(0 if res.wasSuccessful() else 1)
"""
# Modules that mutate repo-root build/temp paths or recursively walk ROOT run
# sequentially after the parallel pool completes to prevent filesystem races.
SERIAL_MODULES = frozenset({
    "test_documentation.py",
    "test_lineage_producer_artifacts.py",
    "test_minimal_lineage_packaging.py",
    "test_release_v142.py",
})


@dataclass(frozen=True)
class ModuleResult:
    label: str
    elapsed: float
    tests_run: int
    failure_reason: str
    stdout: str
    stderr: str
    details: dict[str, int]


def _is_discoverable(path: Path, root: Path) -> bool:
    parent = path.parent
    while parent != root:
        if not (parent / "__init__.py").is_file():
            return False
        parent = parent.parent
    return True


def _has_executable_code(path: Path) -> bool:
    try:
        body = ast.parse(path.read_text(encoding="utf-8"), filename=str(path)).body
    except SyntaxError:
        return True
    if not body:
        return False
    return not (
        len(body) == 1
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    )


def find_unsupported_package_inits(start_dir: Path) -> list[str]:
    root = start_dir.resolve()
    unsupported: list[str] = []
    for init_py in sorted(root.rglob("__init__.py")):
        rel = init_py.relative_to(root)
        if any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
            continue
        if _is_discoverable(init_py, root) and _has_executable_code(init_py):
            unsupported.append(rel.as_posix())
    return unsupported


def discover_test_files(start_dir: Path, pattern: str = "test*.py") -> list[Path]:
    root = start_dir.resolve()
    files = [
        p for p in root.rglob(pattern)
        if p.is_file() and _is_discoverable(p, root)
        and not any(part.startswith(".") or part == "__pycache__" for part in p.relative_to(root).parts)
    ]
    return sorted(files, key=lambda p: (-p.stat().st_size, p.relative_to(root).as_posix()))


def _worker_tempdir_parent() -> str | None:
    if (
        os.name == "posix"
        and len(tempfile.gettempdir()) > 20
        and os.path.isdir("/tmp")
        and os.access("/tmp", os.W_OK | os.X_OK)
    ):
        return "/tmp"
    return None


def run_module(
    path: Path,
    start_dir: Path,
    *,
    pattern: str = "test*.py",
    python: str = sys.executable,
) -> ModuleResult:
    rel = path.relative_to(start_dir)
    label = rel.as_posix()
    module_name = ".".join(rel.with_suffix("").parts)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="u", dir=_worker_tempdir_parent()) as tmpdir:
        env = {
            **os.environ,
            "TMPDIR": tmpdir,
            "TEMP": tmpdir,
            "TMP": tmpdir,
            "PYTHON_COLORS": "0",
            "NO_COLOR": "1",
        }
        env.setdefault("GIT_TERMINAL_PROMPT", "0")
        cmd = [python, "-c", MODULE_RUNNER, str(start_dir), module_name, pattern, str(path.resolve())]
        proc = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
    elapsed = time.monotonic() - started
    matches = list(RAN_TESTS_RE.finditer(proc.stderr))
    tests_run = int(matches[-1].group(1)) if matches else 0
    status_kind = ""
    details: dict[str, int] = {}
    if matches:
        status_match = STATUS_LINE_RE.search(proc.stderr[matches[-1].end() :])
        if status_match:
            status_kind = status_match.group(1)
            if status_match.group(2):
                for key, raw_count in DETAIL_ITEM_RE.findall(status_match.group(2)):
                    details[key] = details.get(key, 0) + int(raw_count)
    if proc.returncode != 0:
        reason = f"exit code {proc.returncode}"
    elif not matches or status_kind not in ("OK", "NO TESTS RAN"):
        reason = "missing OK unittest summary"
    elif status_kind == "NO TESTS RAN" and tests_run != 0:
        reason = "inconsistent unittest summary"
    else:
        reason = ""
    return ModuleResult(label, elapsed, tests_run, reason, proc.stdout, proc.stderr, details)


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return value


def _normalize_exclude_prefixes(raw_values: list[str] | None) -> tuple[str, ...]:
    prefixes: list[str] = []
    seen: set[str] = set()
    for raw in raw_values or ():
        for token in raw.split():
            if not EXCLUDE_PREFIX_RE.match(token):
                raise ValueError(f"invalid --exclude-prefix token: {token!r}")
            if token not in seen:
                seen.add(token)
                prefixes.append(token)
    return tuple(prefixes)


def shard_test_files(
    parallel_files: list[Path], serial_files: list[Path], start_dir: Path, *, shard_index: int, shard_count: int
) -> tuple[list[Path], list[Path]]:
    if shard_count < 1:
        raise ValueError(f"--shard-count must be >= 1, got {shard_count}")
    if shard_index < 1 or shard_index > shard_count:
        raise ValueError(f"--shard-index ({shard_index}) must be between 1 and --shard-count ({shard_count})")
    total = len(parallel_files) + len(serial_files)
    if shard_count > total:
        raise ValueError(f"--shard-count ({shard_count}) exceeds matched test module count ({total})")
    root = start_dir.resolve()
    par_buckets: list[list[Path]] = [[] for _ in range(shard_count)]
    ser_buckets: list[list[Path]] = [[] for _ in range(shard_count)]
    loads = [0] * shard_count

    def _pack(paths: list[Path], buckets: list[list[Path]]) -> None:
        ranked = sorted(
            ((p.stat().st_size, p.resolve().relative_to(root).as_posix(), p) for p in paths),
            key=lambda item: (-item[0], item[1]),
        )
        for size, _rel, path in ranked:
            target = min(range(shard_count), key=lambda idx: (loads[idx], idx))
            buckets[target].append(path)
            loads[target] += max(size, 1)

    _pack(parallel_files, par_buckets)
    _pack(serial_files, ser_buckets)
    return par_buckets[shard_index - 1], ser_buckets[shard_index - 1]


def _checkout_lock_root(start_dir: Path) -> Path:
    resolved = start_dir.resolve()
    for candidate in (resolved, *resolved.parents):
        if (candidate / ".git").exists() or (candidate / "pyproject.toml").is_file():
            return candidate
    return resolved


def _checkout_lock_path(start_dir: Path) -> Path:
    checkout_root = _checkout_lock_root(start_dir)
    digest = hashlib.blake2b(str(checkout_root).encode("utf-8"), digest_size=8).hexdigest()
    base = Path("/tmp") if (os.name == "posix" and os.path.isdir("/tmp") and os.access("/tmp", os.W_OK | os.X_OK)) else Path(tempfile.gettempdir())
    lock_dir = base / f"cm-unittest-{os.getuid()}"
    lock_dir.mkdir(mode=0o700, exist_ok=True)
    st = os.lstat(lock_dir)
    if not os.path.isdir(lock_dir) or lock_dir.is_symlink() or st.st_uid != os.getuid() or (st.st_mode & 0o077):
        raise PermissionError(f"unsafe shard lock directory: {lock_dir}")
    return lock_dir / f"shard_{digest}.lock"


@contextlib.contextmanager
def _checkout_phase_lock(start_dir: Path, *, exclusive: bool, enabled: bool) -> Iterator[None]:
    """Coordinate parallel (shared) vs serial (exclusive) phases across concurrent local shards."""
    if not enabled or fcntl is None:
        yield
        return
    lock_path = _checkout_lock_path(start_dir)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-s", "--start-dir", default="tests")
    parser.add_argument("-p", "--pattern", default="test*.py")
    parser.add_argument(
        "--modules",
        nargs="+",
        help="Optional explicit test module paths relative to --start-dir.",
    )
    parser.add_argument(
        "--exclude-prefix",
        action="extend",
        nargs="*",
        default=[],
        help="Optional test module stem prefix(es) to skip (space-separated or repeatable).",
    )
    parser.add_argument("--shard-index", type=_positive_int, default=None, help="1-based shard index (requires --shard-count).")
    parser.add_argument("--shard-count", type=_positive_int, default=None, help="Total deterministic shards >= 1 (requires --shard-index).")
    parser.add_argument("-j", "--workers", type=_positive_int, default=min(os.cpu_count() or 4, 8))
    parser.add_argument("--top", type=int, default=10)
    args = parser.parse_args(argv)

    if (args.shard_index is None) != (args.shard_count is None):
        print("ERROR: --shard-index and --shard-count must be provided together", file=sys.stderr)
        return 1
    if args.shard_index is not None and args.shard_count is not None and args.shard_index > args.shard_count:
        print(f"ERROR: --shard-index ({args.shard_index}) must be <= --shard-count ({args.shard_count})", file=sys.stderr)
        return 1

    try:
        exclude_prefixes = _normalize_exclude_prefixes(args.exclude_prefix)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    start_dir = Path(args.start_dir).resolve()
    unsupported_inits = find_unsupported_package_inits(start_dir)
    if unsupported_inits:
        joined = ", ".join(unsupported_inits)
        print(f"ERROR: unsupported non-empty package __init__.py (may define TestCase/load_tests): {joined}", file=sys.stderr)
        return 1

    if args.modules and exclude_prefixes:
        print("ERROR: --exclude-prefix cannot be combined with --modules", file=sys.stderr)
        return 1

    if args.modules:
        files = []
        for rel in args.modules:
            candidate = (start_dir / rel).resolve()
            if (
                candidate.suffix != ".py"
                or not candidate.is_file()
                or not candidate.is_relative_to(start_dir)
                or not _is_discoverable(candidate, start_dir)
            ):
                print(f"ERROR: test module not found under {start_dir}: {rel}", file=sys.stderr)
                return 1
            files.append(candidate)
        files = sorted(set(files))
    else:
        files = discover_test_files(start_dir, args.pattern)
    if exclude_prefixes:
        discovered_count = len(files)
        kept_files = [p for p in files if not p.stem.startswith(exclude_prefixes)]
        skipped_count = discovered_count - len(kept_files)
        print(
            f"Excluded {skipped_count} test module(s) matching prefixes: {', '.join(exclude_prefixes)}"
        )
        files = kept_files
        if discovered_count and not files:
            print(
                f"ERROR: all {discovered_count} discovered test module(s) were excluded by --exclude-prefix",
                file=sys.stderr,
            )
            return 1
    if not files:
        print(f"ERROR: no test modules matched {args.pattern!r} under {start_dir}", file=sys.stderr)
        return 1

    parallel_files = [p for p in files if p.relative_to(start_dir).as_posix() not in SERIAL_MODULES]
    serial_files = [p for p in files if p.relative_to(start_dir).as_posix() in SERIAL_MODULES]
    if args.shard_count is not None:
        assert args.shard_index is not None
        total_modules = len(parallel_files) + len(serial_files)
        try:
            parallel_files, serial_files = shard_test_files(
                parallel_files, serial_files, start_dir, shard_index=args.shard_index, shard_count=args.shard_count
            )
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(
            f"Shard {args.shard_index}/{args.shard_count}: selected {len(parallel_files) + len(serial_files)} "
            f"of {total_modules} test module(s) ({len(parallel_files)} parallel, {len(serial_files)} serial)"
        )
    workers = min(args.workers, len(parallel_files)) if parallel_files else 1
    shard_lock = args.shard_count is not None and args.shard_count > 1
    results: list[ModuleResult] = []
    started = time.monotonic()
    if parallel_files:
        with _checkout_phase_lock(start_dir, exclusive=False, enabled=shard_lock):
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results.extend(
                    f.result()
                    for f in as_completed(
                        pool.submit(run_module, p, start_dir, pattern=args.pattern)
                        for p in parallel_files
                    )
                )
    if serial_files:
        with _checkout_phase_lock(start_dir, exclusive=True, enabled=shard_lock):
            for path in serial_files:
                results.append(run_module(path, start_dir, pattern=args.pattern))
    wall = time.monotonic() - started

    failures = sorted((r for r in results if r.failure_reason), key=lambda r: r.label)
    for failed in failures:
        print(f"FAIL: {failed.label} ({failed.failure_reason})", file=sys.stderr)
        output = "\n".join(s for s in (failed.stdout.rstrip(), failed.stderr.rstrip()) if s)
        if output:
            print(output, file=sys.stderr)

    if args.top > 0:
        slowest = sorted(results, key=lambda r: (-r.elapsed, r.label))[: args.top]
        print(f"Slowest {len(slowest)} test modules:")
        for item in slowest:
            print(f"  {item.elapsed:6.2f}s  {item.tests_run:4d} tests  {item.label}")

    total_tests = sum(r.tests_run for r in results)
    cpu_sum = sum(r.elapsed for r in results)
    if not failures and total_tests == 0:
        print("ERROR: 0 unittest cases executed across all discovered modules", file=sys.stderr)
        return 1
    detail_parts = [
        f"{key}={total}"
        for key in DETAIL_KEYS
        if (total := sum(r.details.get(key, 0) for r in results))
    ]
    if failures:
        status = f"FAILED ({', '.join([f'{len(failures)} module(s) failed', *detail_parts])})"
    else:
        status = f"OK ({', '.join(detail_parts)})" if detail_parts else "OK"
    print(f"Ran {total_tests} tests across {len(results)} modules in {wall:.2f}s (sum {cpu_sum:.1f}s, {workers} workers): {status}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
