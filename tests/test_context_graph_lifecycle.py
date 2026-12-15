"""Offline lifecycle tests for the optional local repository graph (issue #913).

Every test here builds a real throwaway Git repository and runs the whole
lifecycle against it with an injected indexer. No graph package is installed,
imported, or required, and nothing leaves this machine: the provider seam is a
callable, so the parts this repository is responsible for -- what gets
materialized, what the manifest binds, how a generation is published, and when
a consumer must refuse one -- are all provable locally.

``NetworkIsolationTests`` is the one place a socket is opened at all. It binds a
listener on loopback in this process and proves a sandboxed child cannot reach
it, which is the only honest way to test a network boundary: an assertion about
proxy variables would have passed on code that had none.
"""

from __future__ import annotations

import base64
import contextlib
import csv
import dataclasses
import hashlib
import io
import json
import os
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import unicodedata
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from code_mower import context_graph
from code_mower import context_graph_command as command
from code_mower import context_graph_lifecycle as lifecycle
from code_mower.context_contract import ContextError


PIN = lifecycle.GraphifyPin(
    distribution="graphifyy",
    version="0.9.58",
    wheel_sha256="a" * 64,
    options=("--no-network",),
)
NOW = datetime(2026, 3, 1, 9, 30, tzinfo=timezone.utc)


def git(repository: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=True,
        capture_output=True,
        text=True,
        env={
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(repository),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        },
    ).stdout


def make_repository(root: Path) -> Path:
    """A small repository with a tracked file, an ignored file and a secret."""
    repository = root / "checkout"
    repository.mkdir()
    git(repository, "init", "-q", "-b", "main")
    (repository / "example_pkg").mkdir()
    (repository / "example_pkg" / "config.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repository / "README.md").write_text("# example\n", encoding="utf-8")
    (repository / ".gitignore").write_text("scratch/\n", encoding="utf-8")
    git(repository, "add", ".")
    git(repository, "commit", "-q", "-m", "initial")
    # Present in the working tree at build time, and tracked by nothing.
    (repository / "scratch").mkdir()
    (repository / "scratch" / "notes.txt").write_text("private working note\n", encoding="utf-8")
    (repository / "untracked-secret.env").write_text("TOKEN=not-a-real-secret\n", encoding="utf-8")
    return repository


class FakeChild:
    """Enough of ``subprocess.Popen`` to stand in for the provider process.

    The adapter no longer hands the run to ``subprocess.run``: it opens the
    child itself so the child can lead its own process group and the whole
    group can be stopped if the run overruns. A stand-in is therefore a context
    manager that gets waited on, and a ``CompletedProcess`` no longer describes
    what the launch produces.

    ``pid`` is deliberately never a live process. A stand-in that carried a real
    pid -- this process's own, say -- would have a test signalling a process
    group it is itself a member of.
    """

    def __init__(self, returncode: int = 0, *, overruns: bool = False) -> None:
        self.returncode = returncode
        self.pid = -1
        self.killed = False
        self._overruns = overruns

    def __enter__(self) -> "FakeChild":
        return self

    def __exit__(self, *exception: object) -> bool:
        return False

    def wait(self, timeout: float | None = None) -> int:
        if self._overruns:
            raise subprocess.TimeoutExpired("graphify", timeout or 0)
        return self.returncode

    def poll(self) -> int | None:
        # ``None`` means the leader is still running, which is exactly the
        # state an overrun leaves it in: the wait gave up on it, not the other
        # way round.
        return None if self._overruns else self.returncode

    def kill(self) -> None:
        self.killed = True


def recording_indexer(payload: bytes = b"graph-bytes", *, completeness: str = lifecycle.COMPLETE,
                      seen: list | None = None, indexed_files: int = 0,
                      unsupported_inputs: int = 0):
    """An indexer that writes a fixed artifact and records what it was shown."""

    def run(request: lifecycle.IndexRequest) -> lifecycle.IndexResult:
        if seen is not None:
            seen.append(request)
        request.output_path.write_bytes(payload)
        return lifecycle.IndexResult(
            completeness=completeness,
            indexed_files=indexed_files,
            unsupported_inputs=unsupported_inputs,
        )

    return run


class TemporaryWorkspace(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name).resolve()
        self.state = self.root / "state"
        self.repository = make_repository(self.root)

    def build(self, **overrides):
        arguments = {
            "pin": PIN,
            "indexer": recording_indexer(),
            "root": self.state,
            "now": NOW,
        }
        arguments.update(overrides)
        return lifecycle.build_graph(self.repository, **arguments)


class PinTests(unittest.TestCase):
    def test_accepts_one_exact_release(self) -> None:
        pin = lifecycle.load_pin(
            {"distribution": "graphifyy", "version": "0.9.58", "wheel_sha256": "b" * 64}
        )
        self.assertEqual(pin.requirement, "graphifyy==0.9.58")
        # A pin that names no options is still a restricted pin: the adoption
        # conditions are not the operator's to omit by leaving a field out.
        self.assertEqual(pin.options, ("--code-only", "--no-cluster"))

    def test_the_required_extraction_restrictions_are_always_carried(self) -> None:
        """Code-only and no-cluster are conditions of the adopt decision.

        They are prepended into the pin rather than added at the launch site,
        so the manifest records the run that actually happened. A pin that
        already names one keeps exactly one copy of it, and whatever else it
        names is preserved after them.
        """
        pin = lifecycle.load_pin(
            {"distribution": "graphifyy", "version": "0.9.58", "wheel_sha256": "b" * 64,
             "options": ["--no-cluster", "--max-workers", "4"]}
        )
        self.assertEqual(pin.options, ("--code-only", "--no-cluster", "--max-workers", "4"))

    def test_rejects_options_that_undo_the_extraction_restrictions(self) -> None:
        """An option that re-enables clustering or non-code extraction is refused.

        Overriding it by argument order would leave the pin claiming one thing
        and the provider doing another; refusing says so where an operator can
        see it.
        """
        for option in ("--cluster", "--no-code-only", "--code-only=false", "--no-cluster=0"):
            with self.subTest(option=option):
                with self.assertRaises(ContextError):
                    lifecycle.load_pin(
                        {"distribution": "graphifyy", "version": "0.9.58", "wheel_sha256": "b" * 64,
                         "options": [option]}
                    )

    def test_the_options_bound_is_applied_to_what_actually_runs(self) -> None:
        """The bound counts the normalized tuple, not what the file spelled.

        Counting the raw list let a pin pass validation and then normalize into
        one option too many, so its own ``as_metadata`` could no longer be read
        back: a build could publish a generation whose manifest is invalid the
        moment anything reloads it, pruning the last usable generation for one
        nothing can read. The bound now refuses it wherever the pin is made.
        """
        source = {
            "distribution": "graphifyy",
            "version": "0.9.58",
            "wheel_sha256": "b" * 64,
            "options": [f"--flag-{index}" for index in range(lifecycle.MAX_EXTRACT_OPTIONS - 1)],
        }
        with self.assertRaises(ContextError):
            lifecycle.load_pin(source)
        with self.assertRaises(ContextError):
            lifecycle.GraphifyPin(
                distribution="graphifyy",
                version="0.9.58",
                wheel_sha256="b" * 64,
                options=tuple(source["options"]),
            )

    def test_a_pin_at_the_bound_round_trips_through_its_own_metadata(self) -> None:
        """Normalization is a fixed point, so a published manifest can be reread.

        The required flags are dropped wherever they appear and re-prepended
        exactly once, so a pin holding the most options it may hold reloads to
        an equal pin rather than growing by two each time it is written out.
        """
        extra = [f"--flag-{index}" for index in range(lifecycle.MAX_EXTRACT_OPTIONS - 2)]
        pin = lifecycle.load_pin(
            {"distribution": "graphifyy", "version": "0.9.58", "wheel_sha256": "b" * 64,
             "options": extra}
        )
        self.assertEqual(len(pin.options), lifecycle.MAX_EXTRACT_OPTIONS)
        self.assertEqual(lifecycle.load_pin(pin.as_metadata()), pin)
        self.assertEqual(lifecycle.load_pin(pin.as_metadata()).options, pin.options)

    def test_rejects_ranges_and_unpinned_shapes(self) -> None:
        """A range, a marker, or a missing digest lets a build drift silently."""
        for version in (">=0.9", "0.9.*", "latest", "", "0.9.58; python_version>'3'"):
            with self.subTest(version=version):
                with self.assertRaises(ContextError):
                    lifecycle.load_pin(
                        {"distribution": "graphifyy", "version": version, "wheel_sha256": "b" * 64}
                    )

    def test_rejects_missing_or_malformed_artifact_digest(self) -> None:
        for digest in (None, "", "b" * 63, "not-hex" + "b" * 57):
            with self.subTest(digest=digest):
                with self.assertRaises(ContextError):
                    lifecycle.load_pin(
                        {"distribution": "graphifyy", "version": "0.9.58", "wheel_sha256": digest}
                    )

    def test_rejects_unknown_fields(self) -> None:
        with self.assertRaises(ContextError):
            lifecycle.load_pin(
                {"distribution": "graphifyy", "version": "0.9.58", "wheel_sha256": "b" * 64,
                 "index_url": "https://example.invalid/simple"}
            )


class CensusAndMaterializationTests(TemporaryWorkspace):
    def test_census_reads_the_commit_not_the_working_tree(self) -> None:
        commit, _ = lifecycle.resolve_revision(self.repository)
        census = lifecycle.read_tracked_census(self.repository, commit)
        self.assertEqual(
            [entry.path for entry in census.entries],
            [".gitignore", "README.md", "example_pkg/config.py"],
        )

    def test_census_digest_changes_when_tracked_content_changes(self) -> None:
        commit, _ = lifecycle.resolve_revision(self.repository)
        before = lifecycle.read_tracked_census(self.repository, commit).digest
        (self.repository / "README.md").write_text("# example changed\n", encoding="utf-8")
        git(self.repository, "commit", "-q", "-am", "change")
        after_commit, _ = lifecycle.resolve_revision(self.repository)
        self.assertNotEqual(before, lifecycle.read_tracked_census(self.repository, after_commit).digest)

    def test_symlinks_and_submodules_are_skipped_rather_than_followed(self) -> None:
        """A tracked symlink can name a target the build was never shown."""
        os.symlink("/etc/passwd", self.repository / "linked.py")
        git(self.repository, "add", "linked.py")
        git(self.repository, "commit", "-q", "-m", "symlink")
        commit, _ = lifecycle.resolve_revision(self.repository)
        census = lifecycle.read_tracked_census(self.repository, commit)
        self.assertNotIn("linked.py", [entry.path for entry in census.entries])
        self.assertIn(("linked.py", "symlink"), census.skipped)

    def test_committed_provider_state_is_skipped_rather_than_indexed(self) -> None:
        """A tracked ``.graphify`` is an old cache, not content to index.

        Materializing it would let the provider resume from a cache built over
        content this build never saw, and the adapter would then collect
        tracked repository bytes as if the provider had just produced them.
        """
        for name in (".graphify", "vendor/.GRAPH"):
            directory = self.repository / name
            directory.mkdir(parents=True)
            (directory / "cache.json").write_text('{"stale": true}\n', encoding="utf-8")
        git(self.repository, "add", ".graphify", "vendor")
        git(self.repository, "commit", "-q", "-m", "committed provider state")
        commit, _ = lifecycle.resolve_revision(self.repository)
        census = lifecycle.read_tracked_census(self.repository, commit)
        self.assertEqual(
            [entry.path for entry in census.entries],
            [".gitignore", "README.md", "example_pkg/config.py"],
        )
        self.assertIn((".graphify/cache.json", "provider state"), census.skipped)
        self.assertIn(("vendor/.GRAPH/cache.json", "provider state"), census.skipped)
        destination = self.root / "materialized-with-state"
        lifecycle.materialize_tracked_files(self.repository, census, destination)
        self.assertFalse((destination / ".graphify").exists())
        self.assertFalse((destination / "vendor").exists())

    def test_committed_code_mower_state_is_skipped_rather_than_indexed(self) -> None:
        """A tracked ``.code-mower`` is this tool's own state, not content.

        ``context_graph`` refuses a packet that cites into ``.code-mower``
        because a graph that reached in there escaped the checkout it was asked
        to index. The lifecycle has to agree at the other end: if those bytes
        are handed to the indexer in the first place, the evidence contract is
        refusing a citation to content the provider has already read.
        """
        for name in (".code-mower", "vendor/.CODE-MOWER"):
            directory = self.repository / name
            directory.mkdir(parents=True)
            (directory / "packet.json").write_text('{"secret": "packet"}\n', encoding="utf-8")
        git(self.repository, "add", ".code-mower", "vendor")
        git(self.repository, "commit", "-q", "-m", "committed code mower state")
        commit, _ = lifecycle.resolve_revision(self.repository)
        census = lifecycle.read_tracked_census(self.repository, commit)
        self.assertEqual(
            [entry.path for entry in census.entries],
            [".gitignore", "README.md", "example_pkg/config.py"],
        )
        self.assertIn((".code-mower/packet.json", "private state"), census.skipped)
        self.assertIn(("vendor/.CODE-MOWER/packet.json", "private state"), census.skipped)
        destination = self.root / "materialized-with-code-mower"
        lifecycle.materialize_tracked_files(self.repository, census, destination)
        self.assertFalse((destination / ".code-mower").exists())
        self.assertFalse((destination / "vendor").exists())

    def test_the_census_excludes_exactly_the_evidence_contract_roots(self) -> None:
        """The two ends of the policy share one set rather than two copies.

        A name added to ``context_graph._EXCLUDED_ROOTS`` must not have to be
        remembered here as well, so this asserts identity of the object and not
        merely equality of its contents.
        """
        self.assertIs(lifecycle._PRIVATE_STATE_ROOTS, context_graph._EXCLUDED_ROOTS)
        for root in context_graph._EXCLUDED_ROOTS:
            with self.subTest(root=root):
                self.assertIsNotNone(lifecycle._private_state_reason(f"vendor/{root}/file.json"))

    def test_committing_provider_state_does_not_move_the_census_digest(self) -> None:
        # The manifest binds the digest of what was indexed. Committed provider
        # state is not indexed, so it does not enter that digest; it is
        # accounted for in ``skipped`` instead.
        commit, _ = lifecycle.resolve_revision(self.repository)
        before = lifecycle.read_tracked_census(self.repository, commit)
        state = self.repository / ".graph"
        state.mkdir()
        (state / "cache.json").write_text('{"stale": true}\n', encoding="utf-8")
        git(self.repository, "add", ".graph")
        git(self.repository, "commit", "-q", "-m", "state")
        after_commit, _ = lifecycle.resolve_revision(self.repository)
        after = lifecycle.read_tracked_census(self.repository, after_commit)
        self.assertEqual(before.digest, after.digest)
        self.assertNotEqual(before.skipped, after.skipped)

    def test_skipped_paths_are_bounded_like_materialized_ones(self) -> None:
        """The file-count budget bounds what is written, not what is recorded.

        A repository of symlinks, submodules, or committed provider state adds
        nothing to ``entries`` and so passes the tracked-file budget however
        large it gets, while ``skipped`` grows with it. The manifest's
        ``skipped_paths`` is validated against the same bound on every read, so
        an unbounded census would publish a generation, prune its predecessor,
        and then read back ``invalid``. The refusal belongs here, before a build
        has done anything.
        """
        links = [f"link-{index}.py" for index in range(3)]
        for name in links:
            os.symlink("/etc/passwd", self.repository / name)
        # Named, not ``add .``: the workspace deliberately holds an untracked
        # secret, and this test is about the census, not about committing it.
        git(self.repository, "add", *links)
        git(self.repository, "commit", "-q", "-m", "many symlinks")
        commit, _ = lifecycle.resolve_revision(self.repository)
        with mock.patch.object(lifecycle, "MAX_SKIPPED_PATHS", 2):
            with self.assertRaises(ContextError):
                lifecycle.read_tracked_census(self.repository, commit)
        census = lifecycle.read_tracked_census(self.repository, commit)
        self.assertEqual(len(census.skipped), 3)

    def test_materialization_writes_only_tracked_files(self) -> None:
        commit, _ = lifecycle.resolve_revision(self.repository)
        census = lifecycle.read_tracked_census(self.repository, commit)
        destination = self.root / "materialized"
        written = lifecycle.materialize_tracked_files(self.repository, census, destination)
        present = sorted(
            str(path.relative_to(destination))
            for path in destination.rglob("*")
            if path.is_file()
        )
        self.assertEqual(present, [".gitignore", "README.md", "example_pkg/config.py"])
        self.assertEqual(written, census.total_bytes)
        self.assertFalse((destination / "scratch").exists())
        self.assertFalse((destination / "untracked-secret.env").exists())
        self.assertFalse((destination / ".git").exists())

    def test_materialization_is_private_and_non_executable(self) -> None:
        commit, _ = lifecycle.resolve_revision(self.repository)
        census = lifecycle.read_tracked_census(self.repository, commit)
        destination = self.root / "materialized"
        lifecycle.materialize_tracked_files(self.repository, census, destination)
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o700)
        for path in destination.rglob("*"):
            if path.is_file():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_materialization_refuses_an_existing_directory(self) -> None:
        commit, _ = lifecycle.resolve_revision(self.repository)
        census = lifecycle.read_tracked_census(self.repository, commit)
        destination = self.root / "materialized"
        destination.mkdir()
        with self.assertRaises(ContextError):
            lifecycle.materialize_tracked_files(self.repository, census, destination)

    def test_escaping_census_paths_are_rejected(self) -> None:
        escaping = ("/etc/passwd", "../outside.py", "a/../../b.py", ".git/config",
                    "vendor/.git/config", "a\\b.py", ".graphify/cache.json",
                    "vendor/.GRAPH/cache.json", ".code-mower/packets/one.json",
                    "docs/.CODE-MOWER/evidence.json")
        for index, path in enumerate(escaping):
            with self.subTest(path=path):
                census = lifecycle.TrackedCensus(
                    entries=(lifecycle.TrackedEntry("100644", "0" * 40, path, 1),),
                    skipped=(),
                    digest="c" * 64,
                )
                with self.assertRaises(ContextError):
                    lifecycle.materialize_tracked_files(
                        self.repository, census, self.root / f"escape-{index}"
                    )


class ScrubbedEnvironmentTests(TemporaryWorkspace):
    def test_indexer_never_inherits_ambient_credentials(self) -> None:
        seen: list[lifecycle.IndexRequest] = []
        secrets = {
            "GITHUB_TOKEN": "not-a-real-token",
            "ANTHROPIC_API_KEY": "not-a-real-key",
            "AWS_SECRET_ACCESS_KEY": "not-a-real-key",
            "GRAPHIFY_API_KEY": "not-a-real-key",
        }
        previous = {name: os.environ.get(name) for name in secrets}
        os.environ.update(secrets)
        try:
            self.build(indexer=recording_indexer(seen=seen))
        finally:
            for name, value in previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        environment = seen[0].environment
        for name in secrets:
            self.assertNotIn(name, environment)
        self.assertEqual(environment["no_proxy"], "*")
        self.assertEqual(environment["https_proxy"], "")
        self.assertEqual(environment["GIT_TERMINAL_PROMPT"], "0")

    def test_provider_home_is_redirected_away_from_the_operator(self) -> None:
        seen: list[lifecycle.IndexRequest] = []
        self.build(indexer=recording_indexer(seen=seen))
        home = Path(seen[0].environment["HOME"])
        self.assertNotEqual(home, Path.home())
        self.assertTrue(str(home).startswith(str(self.state)))

    def test_allowlist_drops_everything_it_does_not_name(self) -> None:
        environment = lifecycle.scrubbed_environment(home=self.root / "h", temporary=self.root / "t")
        allowed = set(lifecycle._ENVIRONMENT_ALLOWLIST) | set(lifecycle._NETWORK_DENY) | {
            "HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
        }
        self.assertEqual(set(environment) - allowed, set())


class ListingStreamTests(unittest.TestCase):
    """The census consumes its listing as it arrives, bounded, and stops the reader.

    Capturing the whole listing first put a repository's worth of metadata in
    this process before any census bound could be checked, so a tree far past
    every budget exhausted memory instead of being refused at the budget. The
    reader is a stand-in here because a repository large enough to prove the
    bound for real would be the thing the bound exists to avoid.
    """

    class Reader:
        """Enough of ``Popen`` for the record stream: a pipe and an exit status."""

        def __init__(self, payload: bytes, returncode: int = 0) -> None:
            self.stdout = io.BytesIO(payload)
            self.returncode = returncode
            self.killed = False

        def wait(self, timeout: float | None = None) -> int:
            return self.returncode

        def poll(self) -> int | None:
            return self.returncode if self.killed else None

        def kill(self) -> None:
            self.killed = True

    def records(self, payload: bytes, returncode: int = 0) -> list[str]:
        return list(lifecycle._read_records(self.Reader(payload, returncode)))

    def test_records_are_split_on_the_delimiter(self) -> None:
        self.assertEqual(self.records(b"one\0two\0"), ["one", "two"])

    def test_a_run_of_bytes_past_the_record_bound_is_refused(self) -> None:
        # No delimiter, so nothing can be classified and nothing can be
        # released: this is exactly the shape that grows without limit.
        with self.assertRaises(ContextError):
            self.records(b"x" * (lifecycle.MAX_CENSUS_RECORD_BYTES + 1) + b"\0")

    def test_a_stream_that_ends_mid_record_is_refused(self) -> None:
        with self.assertRaises(ContextError):
            self.records(b"one\0two")

    def test_a_reader_that_failed_is_refused_even_after_a_clean_stream(self) -> None:
        with self.assertRaises(ContextError):
            self.records(b"one\0", returncode=1)

    def test_a_consumer_that_stops_early_stops_the_reader_with_it(self) -> None:
        """A refused census must not leave Git enumerating the rest of the tree."""
        reader = self.Reader(b"one\0two\0")
        with mock.patch.object(subprocess, "Popen", lambda *arguments, **keywords: reader):
            with self.assertRaises(ContextError):
                with lifecycle._git_records(Path("/nonexistent"), "ls-tree") as records:
                    next(records)
                    raise ContextError("the consumer reached its budget")
        self.assertTrue(reader.stdout.closed)
        self.assertTrue(reader.killed)


CONNECT_PROBE = """
import socket
import sys

try:
    socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=5).close()
except OSError:
    sys.exit(1)
sys.exit(0)
"""


READ_PROBE = """
import sys

try:
    with open(sys.argv[1], "rb") as handle:
        handle.read(1)
except OSError:
    sys.exit(1)
sys.exit(0)
"""

#: Set by the CI job that installs a real isolation mechanism. There, a host
#: without one is a broken job rather than a host that cannot be asked, so the
#: skip becomes a failure: coverage that silently skips is coverage nobody has.
REQUIRE_CONTAINMENT = "CODE_MOWER_REQUIRE_CONTAINMENT"


def containment_evidence() -> str:
    """Why this host offered no mechanism, in the terms the probe decided in.

    A required job that fails with "none" tells an operator nothing they can
    act on: a launcher can be absent, present but untrusted, or present and
    trusted and unable to start a child at all. So the failure carries the
    control's verdict, each candidate's verdict, and the launcher's own stderr
    -- which is where a refused namespace or an impossible bind says so.
    """
    lines: list[str] = []
    readable = lifecycle._interpreter_read_paths()
    with tempfile.TemporaryDirectory() as scratch:
        lines.append(f"control (no prefix): {lifecycle._classify_probe((), cwd=scratch)}")
        for name, path in lifecycle._SANDBOX_CANDIDATES:
            launcher = lifecycle._trusted_launcher(path)
            if launcher is None:
                lines.append(f"{name} at {path}: exists={os.path.exists(path)}, not trusted")
                continue
            prefix = lifecycle._prefix_for(
                lifecycle.Containment(name=name, launcher=launcher),
                writable=(scratch,),
                readable=readable,
            )
            started = subprocess.run(
                [*prefix, sys.executable, "-c", "print('started')"],
                check=False,
                capture_output=True,
                timeout=120,
                cwd=scratch,
            )
            lines.append(
                f"{name} at {path}: verdict={lifecycle._classify_probe(prefix, cwd=scratch)}"
                f" start={started.returncode} stdout={started.stdout[:200]!r}"
                f" stderr={started.stderr[:400]!r}"
            )
    return "\n".join(lines)


def require_containment(test: unittest.TestCase) -> lifecycle.Containment:
    mechanism = lifecycle.containment_mechanism()
    if mechanism is None:
        if os.environ.get(REQUIRE_CONTAINMENT) == "1":
            test.fail(
                "this job requires a verified isolation mechanism and this host offers none\n"
                + containment_evidence()
            )
        test.skipTest("this host offers no OS sandbox that contains a child process")
    return mechanism


def install_provider(
    environment: Path,
    *,
    pin: lifecycle.GraphifyPin = PIN,
    script: str = "graphify",
    distribution: str | None = None,
    version: str | None = None,
    body: str = "#!/bin/sh\nexit 0\n",
    record: bool = True,
    digest: bool = True,
) -> Path:
    """A pinned provider the way an installer really leaves one on disk.

    A virtual environment holding a console script and the ``.dist-info`` the
    installer wrote for the distribution that provided it: ``METADATA`` naming
    the release, and a ``RECORD`` claiming the script by the relative path a
    wheel's ``RECORD`` uses for it. The identity check reads exactly this, so a
    fixture that faked it would prove nothing.

    ``distribution`` and ``version`` default to the pin's, so the ordinary call
    installs what the pin names; naming them differently is how a test installs
    something else under the same script name.
    """
    name = distribution if distribution is not None else pin.distribution
    released = version if version is not None else pin.version
    scripts = environment / "bin"
    scripts.mkdir(parents=True, exist_ok=True)
    (environment / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    executable = scripts / script
    executable.write_text(body, encoding="utf-8")
    executable.chmod(0o700)
    site_packages = environment / "lib" / "python3.12" / "site-packages"
    dist_info = site_packages / f"{name.replace('-', '_')}-{released}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {released}\n"
        "Summary: a stand-in for a pinned provider\n"
        # Past the header block, because the real file carries a description
        # and the reader must stop at the blank line rather than keep matching
        # lines that look like headers.
        "\nVersion: 9.9.9\nName: not-the-pinned-distribution\n",
        encoding="utf-8",
    )
    if record:
        # The relative spelling a wheel uses for a console script: three levels
        # up from ``site-packages`` to the environment root, then ``bin``.
        recorded = f"../../../bin/{script}"
        if digest:
            encoded = base64.urlsafe_b64encode(
                hashlib.sha256(executable.read_bytes()).digest()
            ).decode().rstrip("=")
            line = f"{recorded},sha256={encoded},{executable.stat().st_size}\n"
        else:
            line = f"{recorded},,\n"
        (dist_info / "RECORD").write_text(
            f"{line}{dist_info.name}/METADATA,,\n{dist_info.name}/RECORD,,\n", encoding="utf-8"
        )
    return executable


@contextlib.contextmanager
def stand_in_installation():
    """An install whose identity is taken as checked.

    The identity check reads a real ``.dist-info``, which only a host with the
    pinned provider installed actually has. Tests about argv, streams, and
    collection stand it in for the same reason they stand in the exposure;
    ``ProviderIdentityTests`` runs it for real against a real install.
    """
    with mock.patch.object(lifecycle, "_verify_provider_installation", lambda command, **_: None):
        yield


@contextlib.contextmanager
def stand_in_containment(prefix: tuple[str, ...]):
    """A verified mechanism whose argv is a fixed stand-in.

    The real prefix is a function of the host, so a test that wants to read the
    argv a launch was given -- rather than to prove containment -- pins it.
    ``_provider_read_paths`` goes with it: the exposure a build computes names
    an install that only a host with the pinned provider on it actually has,
    and so does the pin check that install is read for.
    """
    with mock.patch.object(
        lifecycle, "containment_mechanism", lambda: lifecycle.Containment("stand-in", "/sandbox")
    ):
        with mock.patch.object(lifecycle, "containment_prefix", lambda **keywords: prefix):
            with mock.patch.object(lifecycle, "_provider_read_paths", lambda command, **_: ()):
                with stand_in_installation():
                    yield


@contextlib.contextmanager
def no_containment():
    """A host that offers no mechanism at all."""
    with mock.patch.object(lifecycle, "containment_mechanism", lambda: None):
        yield


class NetworkIsolationTests(unittest.TestCase):
    """The provider's network boundary, against a socket that is really there."""

    def setUp(self) -> None:
        self.listener = socket.socket()
        self.addCleanup(self.listener.close)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]

    def connect(self, prefix: tuple[str, ...], *, cwd: Path | None = None) -> int:
        # ``cwd`` names a directory inside the exposure, because that is where a
        # build's provider starts: the boundary does not expose this process's
        # own working directory, and a child asked to start in a directory its
        # sandbox does not have never runs at all.
        return subprocess.run(
            [*prefix, sys.executable, "-c", CONNECT_PROBE, str(self.port)],
            check=False,
            capture_output=True,
            timeout=120,
            cwd=None if cwd is None else str(cwd),
        ).returncode

    def test_an_unsandboxed_child_reaches_the_listening_socket(self) -> None:
        # The control. Without it, a sandboxed child that failed to start for
        # some unrelated reason would read as proof of isolation.
        self.assertEqual(self.connect(()), 0)

    def real_prefix(self, scratch: Path) -> tuple[str, ...]:
        """The argv this host would really confine a build with."""
        require_containment(self)
        # A checkout of its own: the readable set is now checked against the
        # tree a build would be indexing, so this call has to name one.
        return lifecycle.containment_prefix(
            writable=(scratch,),
            readable=lifecycle._interpreter_read_paths(),
            repository=self.root_outside(),
        )

    def test_a_sandboxed_child_cannot_reach_the_listening_socket(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            prefix = self.real_prefix(Path(scratch))
            self.assertEqual(self.connect(prefix, cwd=Path(scratch)), 1)

    def test_the_selected_mechanism_really_contains_a_child_on_this_host(self) -> None:
        """The integration control: the real mechanism, not a stand-in for one.

        The synthetic launchers below pin the classification *algorithm* on
        every host, including hosts with no sandbox at all. They cannot show
        that ``sandbox-exec`` or ``bwrap`` as this module spells them actually
        confines anything. Where one of them is available, this runs it for
        real: an unconfined child must reach a listener that is really there
        and read a secret planted outside its exposure, and a child under the
        selected prefix must do neither.
        """
        with tempfile.TemporaryDirectory() as scratch:
            prefix = self.real_prefix(Path(scratch))
            self.assertEqual(lifecycle._classify_probe((), cwd=scratch), lifecycle._REACHED)
            self.assertEqual(lifecycle._classify_probe(prefix, cwd=scratch), lifecycle._CONTAINED)

    def test_the_selected_mechanism_hides_a_file_outside_the_exposure(self) -> None:
        """The filesystem half, named separately from the classifier that uses it.

        The reproduction this replaces read an external ignored ``.env`` through
        the selected sandbox: the macOS profile denied the network and allowed
        the whole host filesystem, and ``--dev-bind / /`` did the same on Linux.
        A working directory is not a boundary. What is exposed is exposed; a
        secret beside it is not there at all.
        """
        with tempfile.TemporaryDirectory() as scratch:
            prefix = self.real_prefix(Path(scratch))
            exposed = Path(scratch) / "inside"
            exposed.write_text("visible", encoding="utf-8")
            hidden = self.root_outside() / ".env"
            hidden.write_text("SECRET=planted", encoding="utf-8")
            self.assertEqual(self.read_through(prefix, exposed, cwd=Path(scratch)), 0)
            self.assertEqual(self.read_through(prefix, hidden, cwd=Path(scratch)), 1)

    def root_outside(self) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name)

    def read_through(self, prefix: tuple[str, ...], path: Path, *, cwd: Path | None = None) -> int:
        return subprocess.run(
            [*prefix, sys.executable, "-c", READ_PROBE, str(path)],
            check=False,
            capture_output=True,
            timeout=120,
            cwd=None if cwd is None else str(cwd),
        ).returncode

    def test_a_mechanism_that_denies_only_the_network_is_not_a_boundary(self) -> None:
        """Half a boundary classifies as none.

        A launcher that gives its child an empty network namespace and leaves
        the host filesystem in place is exactly what this module used to select.
        The child reports it, and the classification refuses it rather than
        recording the half it liked.
        """
        launcher = self.network_only_launcher(self.closed_port())
        self.assertEqual(lifecycle._classify_probe((launcher,)), lifecycle._UNUSABLE)

    def network_only_launcher(self, port: int) -> str:
        """Redirects the probe at a closed port but leaves the secret readable."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "network-only-launcher"
        path.write_text(f'#!/bin/sh\nexec "$1" "$2" "$3" {port} "$5" "$6"\n', encoding="utf-8")
        path.chmod(0o700)
        return str(path)

    def test_a_launcher_on_PATH_cannot_shadow_a_trusted_one(self) -> None:
        """Every candidate is an absolute path, so ``PATH`` decides nothing.

        A launcher resolved through the inherited ``PATH`` can be shadowed by a
        program that computes the probe's evidence and reports containment
        without establishing any, and the whole verdict is then forged. The
        shadow is planted with the names this module looks for and must not be
        selected -- nor even consulted.
        """
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for name in ("bwrap", "unshare", "sandbox-exec"):
            shadow = Path(directory.name) / name
            shadow.write_text("#!/bin/sh\nexit 40\n", encoding="utf-8")
            shadow.chmod(0o700)
        for _, candidate in lifecycle._SANDBOX_CANDIDATES:
            self.assertTrue(os.path.isabs(candidate), candidate)
            self.assertFalse(candidate.startswith(directory.name))
        with mock.patch.dict(os.environ, {"PATH": directory.name}):
            with mock.patch.object(
                lifecycle, "_classify_probe", lambda prefix, **keywords: lifecycle._REACHED
            ):
                # Every candidate classifies as "reached", so nothing can be
                # selected; the point is that the shadow was never a candidate.
                self.assertIsNone(lifecycle._probe_containment())

    def test_a_launcher_anybody_could_replace_is_not_trusted(self) -> None:
        """Ownership and ancestry, not just the file's own mode.

        An executable in a directory somebody else may write can be replaced
        between the probe that trusted it and the build that runs it. A
        system launcher is the positive control: root-owned, in root-owned
        directories nobody else may write.
        """
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        launcher = Path(directory.name) / "launcher"
        launcher.write_text("#!/bin/sh\nexit 40\n", encoding="utf-8")
        launcher.chmod(0o700)
        os.chmod(directory.name, 0o777)
        self.assertIsNone(lifecycle._trusted_launcher(str(launcher)))
        self.assertIsNone(lifecycle._trusted_launcher("/nonexistent/launcher"))
        if not os.path.isfile("/usr/bin/env"):  # pragma: no cover - platform
            self.skipTest("no system launcher to use as the positive control")
        # Some images ship /usr/bin/env as a link (Ubuntu's Rust coreutils,
        # for one). A link is refused by design, so the positive control is
        # the file it names, and the link itself must be refused.
        system = os.path.realpath("/usr/bin/env")
        self.assertEqual(lifecycle._trusted_launcher(system), system)
        if system != "/usr/bin/env":
            self.assertIsNone(lifecycle._trusted_launcher("/usr/bin/env"))

    def launcher(self, exit_code: int) -> str:
        """A stand-in launcher, so the classifier is pinned on every host.

        A host that offers no real mechanism -- a Linux host with unprivileged
        user namespaces restricted, say -- would otherwise leave both halves of
        the accept/reject decision untested.
        """
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "launcher"
        path.write_text(f"#!/bin/sh\nexit {exit_code}\n", encoding="utf-8")
        path.chmod(0o700)
        return str(path)

    def closed_port(self) -> int:
        """A loopback port that refuses connections, as an empty namespace does.

        Bound and never listened on, rather than bound and released: a released
        ephemeral port can be handed straight back to the listener this test is
        trying to prove unreachable. Holding it means the refusal is the one
        this test arranged.
        """
        held = socket.socket()
        self.addCleanup(held.close)
        held.bind(("127.0.0.1", 0))
        return held.getsockname()[1]

    def redirecting_launcher(self, port: int) -> str:
        """A stand-in for a launcher that gives its child its own loopback.

        This is the shape ``bwrap --unshare-net`` has: the child really runs,
        loopback really comes up inside the new namespace, and the connection is
        *refused* because the host's listener is not in there with it. The
        launcher runs the probe it was handed against a port nothing is on,
        which is what the child would have seen, and points it at a path that
        does not exist in place of the planted secret, which is what a child
        with no view of the host filesystem sees. ``$6`` is the nonce,
        forwarded so the child can still show it ran: a launcher that swallowed
        it would be a launcher that did not run the probe.
        """
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "namespace-launcher"
        path.write_text(
            f'#!/bin/sh\nexec "$1" "$2" "$3" {port} /nonexistent/secret "$6"\n',
            encoding="utf-8",
        )
        path.chmod(0o700)
        return str(path)

    def test_a_launcher_that_never_runs_the_child_is_rejected(self) -> None:
        """An exit code is not evidence, and the denial code least of all.

        A launcher that exits with the probe's own "could not connect" code
        without executing anything confines nothing, and this is the shape a
        broken or hostile launcher has. Nothing reaches the listener either --
        nothing ran -- so a classifier reading the exit code alone would accept
        it as a boundary and every build would then run its provider
        unconfined. The child's per-run evidence is what separates the two.
        """
        self.assertFalse(lifecycle._prefix_confines((self.launcher(lifecycle._PROBE_BASE),)))

    def test_a_child_that_reached_the_network_stack_is_rejected(self) -> None:
        self.assertFalse(lifecycle._prefix_confines((self.launcher(lifecycle._PROBE_BASE + lifecycle._PROBE_REACHED_LISTENER),)))

    def test_evidence_from_another_run_does_not_prove_this_one(self) -> None:
        """A replayed transcript is not a child that ran.

        The evidence is the digest of a nonce generated for one run, so a
        launcher that printed a previous run's evidence -- or one that parroted
        its own argv -- says nothing about this run.
        """
        stale = hashlib.sha256(b"an-earlier-nonce").hexdigest()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "replaying-launcher"
        path.write_text(
            f"#!/bin/sh\necho {stale}\necho \"$@\"\nexit {lifecycle._PROBE_BASE}\n",
            encoding="utf-8",
        )
        path.chmod(0o700)
        self.assertFalse(lifecycle._prefix_confines((str(path),)))

    def test_a_launcher_that_cannot_start_is_rejected(self) -> None:
        self.assertFalse(lifecycle._prefix_confines(("/nonexistent/launcher",)))

    def test_a_candidate_that_does_not_deny_the_network_is_rejected(self) -> None:
        # ``env`` runs its argument unchanged: a prefix that contains nothing
        # must not be mistaken for a boundary just because it launches.
        passthrough = ("/usr/bin/env",)
        if not os.access(passthrough[0], os.X_OK):  # pragma: no cover - platform
            self.skipTest("no pass-through launcher to test against")
        self.assertFalse(lifecycle._prefix_confines(passthrough))

    def test_a_refused_connection_inside_a_namespace_is_containment(self) -> None:
        """The bubblewrap case: refused by an empty namespace, not by the host.

        Classifying on the child's errno cannot tell that apart from a refusal
        by an unused host port, so a probe that only accepted ``EPERM``-shaped
        denials rejected working bubblewrap isolation and left such hosts unable
        to build at all. The verdict is taken at the listener instead: nothing
        arrived, so the child was contained.
        """
        self.assertTrue(lifecycle._prefix_confines((self.redirecting_launcher(self.closed_port()),)))

    def test_the_probe_proves_its_own_apparatus_before_trusting_a_refusal(self) -> None:
        """No candidate passes if an unsandboxed child cannot reach the listener.

        "Could not connect" only means containment when connecting was possible
        in the first place. If the control fails -- no probe interpreter,
        loopback unavailable -- every candidate would look like a boundary, so
        the whole probe refuses and builds refuse with it.
        """
        calls: list[tuple[str, ...]] = []

        def classify(prefix, **keywords):
            # The probe child starts inside the exposure, so every call names a
            # working directory; what this test reads is the prefix.
            calls.append(tuple(prefix))
            return lifecycle._CONTAINED

        with mock.patch.object(lifecycle, "_classify_probe", classify):
            self.assertIsNone(lifecycle._probe_containment())
        # The control ran, and nothing was probed after it failed.
        self.assertEqual(calls, [()])


#: The census a launch fixture indexes: one Python file, one Markdown file.
#: Only the first is a code input to the pin, so only the first is the
#: denominator completeness is measured against.
CODE_INPUT = "src/app.py"
DOC_INPUT = "docs/guide.md"

#: The bytes a launch fixture actually materializes for each of those, because
#: a manifest row is now checked against them rather than merely shaped like a
#: hash. A census that named files the copy does not hold would be a build that
#: cannot check any row, which is its own (partial) case and has its own test.
FIXTURE_INPUTS = {
    CODE_INPUT: b"def main():\n    return 0\n",
    DOC_INPUT: b"# guide\n",
}

#: What the pin's ``_md5_file`` would return for the code input above. The
#: adapter derives the same value from the copy before the launch, so this is
#: the one digest a finished manifest can carry for ``src/app.py``.
CODE_INPUT_DIGEST = hashlib.md5(FIXTURE_INPUTS[CODE_INPUT], usedforsecurity=False).hexdigest()

#: The same rendered filename in its two canonically equivalent spellings:
#: ``é`` as U+00E9, and ``e`` followed by the U+0301 combining acute. Git holds
#: exact bytes, so these are two tracked entries with two blobs, and a Linux
#: checkout carries both at once. They are meant to render identically -- that
#: is the whole point -- so nothing here tells them apart by eye, and a census
#: fixture rather than a real checkout is the platform-independent way to test
#: the pair: macOS cannot hold both names at the same time.
NFC_INPUT = "src/café.py"
NFD_INPUT = "src/café.py"


def census_of(*paths: str) -> lifecycle.TrackedCensus:
    """A census naming ``paths``, shaped the way ``read_tracked_census`` does."""
    entries = tuple(
        lifecycle.TrackedEntry(
            path=path, mode="100644", blob="0" * 40, size=len(FIXTURE_INPUTS.get(path, b"x"))
        )
        for path in paths
    )
    return lifecycle.TrackedCensus(entries=entries, skipped=(), digest="0" * 64)


def materialize_fixture_inputs(source_root: Path, census: lifecycle.TrackedCensus) -> None:
    """Write the census's own bytes into the copy, as a real build would.

    ``materialize_tracked_files`` puts the commit's blobs here before the
    provider is launched; the launch fixtures used to leave the copy empty,
    which no longer describes a build whose completeness check reads those
    bytes.
    """
    for entry in census.entries:
        destination = source_root.joinpath(*entry.path.split("/"))
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(FIXTURE_INPUTS.get(entry.path, b"x"))


def manifest_row(digest: str = CODE_INPUT_DIGEST) -> dict:
    """One ``save_manifest`` row, in the pin's own shape."""
    return {"mtime": 1.0, "seen": 2.0, "ast_hash": digest, "semantic_hash": digest}


#: What a provider that processed every code input leaves behind: a row per
#: dispatched file, each carrying the content hash that proves its bytes were
#: read. No completion flag and no count -- the pinned manifest has neither.
FINISHED_MANIFEST = {CODE_INPUT: manifest_row()}


class ProviderLaunchTests(TemporaryWorkspace):
    """What ``subprocess_indexer`` actually hands the operating system."""

    def setUp(self) -> None:
        super().setUp()
        # Every artifact path this fixture has handed out, newest last, so a
        # test that launches more than once can name the run it means.
        self.artifacts: list[Path] = []
        # A provider on ``PATH``, because a bare ``--indexer graphify`` is
        # resolved once at construction now rather than looked up again by the
        # launch. The stand-in sits outside the repository: a provider inside
        # the checkout is refused, and that refusal has its own test.
        self.provider_directory = Path(tempfile.mkdtemp(dir=self.root))
        self.provider = self.provider_directory / "graphify"
        self.provider.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.provider.chmod(0o700)
        path = mock.patch.dict(
            os.environ,
            {"PATH": os.pathsep.join([str(self.provider_directory), os.environ.get("PATH", "")])},
        )
        path.start()
        self.addCleanup(path.stop)

    def request(self, pin: lifecycle.GraphifyPin = PIN) -> lifecycle.IndexRequest:
        # A fresh directory per launch, because that is what a build hands the
        # provider: ``materialize_tracked_files`` refuses a destination that
        # already exists, and so the provider never sees state from a prior run.
        source = Path(tempfile.mkdtemp(dir=self.root))
        # The artifact is fresh for the same reason. A build writes it into the
        # generation it is about to publish, and the writer opens it O_EXCL --
        # a path shared between two launches would collide on the second rather
        # than exercise anything, so each request names its own.
        artifact = Path(tempfile.mkdtemp(dir=self.root)) / "graph.bin"
        self.artifacts.append(artifact)
        census = census_of(CODE_INPUT, DOC_INPUT)
        # A real build materializes the census into the copy before launching.
        # The completeness check now reads those bytes, so the fixture has to
        # actually hold them rather than name them.
        materialize_fixture_inputs(source, census)
        return lifecycle.IndexRequest(
            source_root=source,
            output_path=artifact,
            environment={"PATH": os.environ.get("PATH", "")},
            pin=pin,
            commit="a" * 40,
            tree="b" * 40,
            census=census,
        )

    def run_indexer(
        self,
        executable: str,
        *,
        sandbox=("/sandbox", "--deny"),
        report: object = FINISHED_MANIFEST,
        state_directory: str = lifecycle._PROVIDER_OUTPUT_DIRECTORY,
        pin: lifecycle.GraphifyPin = PIN,
    ) -> tuple[list[str], lifecycle.IndexResult]:
        """Launch the adapter with the provider's side of the contract faked.

        ``extract`` writes ``graphify-out/`` beneath the tree it was run over,
        so the stand-in has to leave that output behind for the adapter to
        collect -- an exit status alone is not a finished build.
        """
        request = self.request(pin)
        recorded: list[list[str]] = []
        # What the adapter asked the operating system for, kept beside the argv
        # because the stream arrangement is as much of the contract as it is.
        self.launch_options: list[dict[str, object]] = []

        def fake_popen(argv, **kwargs):
            recorded.append(list(argv))
            self.launch_options.append(dict(kwargs))
            if state_directory:
                written = request.source_root / state_directory
                written.mkdir(exist_ok=True)
                (written / "graph.json").write_text("{}", encoding="utf-8")
                if report is not None:
                    (written / "manifest.json").write_text(json.dumps(report), encoding="utf-8")
            return FakeChild()

        # The stand-in spans the launch as well as the construction: the
        # exposure is built per run, from what *that* run exposes, so the
        # prefix is computed inside ``indexer(request)`` and a host with no
        # real mechanism would otherwise refuse there. ``Popen`` is patched
        # only around the launch, so the Git calls a build makes are never
        # intercepted by this stand-in.
        with stand_in_containment(sandbox):
            indexer = lifecycle.subprocess_indexer(executable, repository=self.repository, pin=pin)
            with mock.patch.object(subprocess, "Popen", fake_popen):
                result = indexer(request)
        return recorded[0], result

    def launched_argv(self, executable: str, *, sandbox=("/sandbox", "--deny")) -> list[str]:
        return self.run_indexer(executable, sandbox=sandbox)[0]

    def test_the_provider_is_launched_inside_the_sandbox(self) -> None:
        argv = self.launched_argv("graphify")
        self.assertEqual(argv[:3], ["/sandbox", "--deny", str(self.provider)])

    def test_the_exposure_is_built_from_what_this_run_writes(self) -> None:
        """The boundary names this request's copy and this request's scratch.

        A prefix computed once, at construction, could not name either: both
        are made per build. The launch would then confine the provider to
        somewhere other than the tree it was asked to index, and the
        redirected ``HOME`` and ``TMPDIR`` the environment points at would be
        absent from the child's filesystem view -- a provider that cannot
        start. So the exposure is read back from the call itself.
        """
        scratch = Path(tempfile.mkdtemp(dir=self.root))
        request = dataclasses.replace(self.request(), writable=(scratch,))
        recorded: list[dict[str, object]] = []

        def record_prefix(**keywords: object) -> tuple[str, ...]:
            recorded.append(dict(keywords))
            return ("/sandbox",)

        def fake_popen(argv, **kwargs):
            written = request.source_root / lifecycle._PROVIDER_OUTPUT_DIRECTORY
            written.mkdir(exist_ok=True)
            (written / "graph.json").write_text("{}", encoding="utf-8")
            (written / "manifest.json").write_text(json.dumps(FINISHED_MANIFEST), encoding="utf-8")
            return FakeChild()

        with stand_in_containment(("/sandbox",)):
            indexer = lifecycle.subprocess_indexer("graphify", repository=self.repository, pin=PIN)
            with mock.patch.object(lifecycle, "containment_prefix", record_prefix):
                with mock.patch.object(subprocess, "Popen", fake_popen):
                    indexer(request)
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["writable"], (request.source_root, scratch))

    def test_the_provider_is_given_no_stream_this_process_has_to_hold(self) -> None:
        """A talkative indexer must not be able to fill this process's memory.

        Nothing reads the provider's stdout or stderr -- completeness comes
        from the report it writes, not from what it printed -- so buffering
        them would only accumulate whatever it chose to log, for up to the
        timeout, under neither the tracked-content budget nor the artifact
        one. Inheriting them instead is not the alternative: diagnostics can
        echo indexed source, and this process may be writing JSON to stdout.
        """
        self.launched_argv("graphify")
        options = self.launch_options[0]
        self.assertNotIn("capture_output", options)
        self.assertEqual(options["stdout"], subprocess.DEVNULL)
        self.assertEqual(options["stderr"], subprocess.DEVNULL)
        self.assertEqual(options["stdin"], subprocess.DEVNULL)

    def test_the_provider_leads_its_own_process_group(self) -> None:
        """A group, so a timed-out run can be stopped as a whole.

        The signal that ends an overrun has to reach workers the provider
        started -- under a launcher such as ``sandbox-exec`` the direct child is
        the launcher, not the indexer -- and a group is the only handle on them
        this process has. Safe only because no stream is inherited.
        """
        self.launched_argv("graphify")
        self.assertIs(self.launch_options[0]["start_new_session"], True)

    def test_the_provider_is_invoked_through_its_documented_extract_interface(self) -> None:
        # The interface the adopt decision evaluated, recorded in
        # docs/graphify-evaluation.md as ``extract`` over a scan target plus
        # options. An ``index --source ... --output ...`` shape would be a
        # different CLI.
        argv = self.launched_argv("graphify")
        self.assertEqual(argv[3:], ["extract", ".", *PIN.options])
        self.assertNotIn("--source", argv)
        self.assertNotIn("--output", argv)

    def test_the_scan_target_is_passed_where_the_pinned_cli_reads_it(self) -> None:
        """The pinned CLI requires a target and reads it from one position only.

        It takes the target as the first positional after the subcommand,
        decides it has one only when that argument does not begin with ``-``,
        and exits 1 with ``must specify a path to scan or a --postgres DSN``
        otherwise. The launch used to pass the options alone, so every real
        build failed before extraction -- and failed as the adapter's generic
        non-zero refusal, which names nothing about the omission.

        ``.`` rather than an absolute path: the child's working directory is
        already the materialized copy, so the relative spelling names that tree
        and nothing about where it sits on this host.
        """
        argv = self.launched_argv("graphify")
        subcommand = argv.index("extract")
        self.assertEqual(argv[subcommand + 1], ".")
        self.assertFalse(argv[subcommand + 1].startswith("-"))
        # Before the options, not after them: an argument that follows a flag is
        # read as that flag's value or skipped, and either way the CLI still
        # sees no path.
        for option in PIN.options:
            self.assertLess(subcommand + 1, argv.index(option))

    def test_the_pinned_cli_would_accept_this_argv(self) -> None:
        """Read the requirement off the staged pinned source, not off a memory.

        The reference under ``.build/graphify-914-reference`` is the CLI this
        pin actually installs. If a later pin stops requiring a positional
        target, or starts reading it from somewhere other than ``sys.argv[2]``,
        this test is what says so rather than a real build failing opaquely.
        """
        reference = (
            Path(__file__).resolve().parent.parent
            / ".build"
            / "graphify-914-reference"
            / "graphify-cli-pinned.py"
        )
        if not reference.is_file():
            # The reference is a local read-only staging of the pinned provider's
            # own source, excluded from the repository rather than vendored into
            # it, so this check runs where it is staged and skips where it is not.
            self.skipTest("pinned CLI reference is not staged in this checkout")
        source = reference.read_text(encoding="utf-8", errors="replace")
        self.assertIn("error: must specify a path to scan or a --postgres DSN", source)
        # The target is ``sys.argv[2]`` and a leading dash means "no path".
        self.assertIn('if sys.argv[2].startswith("-"):', source)
        argv = self.launched_argv("graphify")
        provider = argv.index(str(self.provider))
        # ``sys.argv`` inside the child is the provider and everything after it,
        # so ``sys.argv[2]`` is the second argument past the executable.
        self.assertEqual(argv[provider + 1], "extract")
        self.assertEqual(argv[provider + 2], ".")

    def test_extraction_is_restricted_to_code_and_never_clusters(self) -> None:
        """The adoption conditions are enforced at the launch, not assumed.

        A pin is free to name no options at all, and one that did would
        otherwise have launched the provider into clustering and whatever
        extraction it does by default -- both of which are separate decisions
        nobody has taken.
        """
        bare = lifecycle.GraphifyPin(distribution="graphifyy", version="0.9.58", wheel_sha256="a" * 64)
        argv, _ = self.run_indexer("graphify", pin=bare)
        self.assertEqual(argv[3:], ["extract", ".", "--code-only", "--no-cluster"])

    def test_the_launch_restricts_extraction_even_if_the_pin_did_not(self) -> None:
        # The pin normalizes its own options, so this reaches past the
        # constructor to prove the guarantee does not rest on it alone.
        stripped = lifecycle.GraphifyPin(distribution="graphifyy", version="0.9.58", wheel_sha256="a" * 64)
        object.__setattr__(stripped, "options", ())
        argv, _ = self.run_indexer("graphify", pin=stripped)
        self.assertEqual(argv[3:], ["extract", ".", "--code-only", "--no-cluster"])

    def test_the_collected_artifact_holds_the_state_the_provider_wrote(self) -> None:
        _, result = self.run_indexer("graphify")
        self.assertEqual(result.completeness, lifecycle.COMPLETE)
        # One of the two census files is a code input to this pin; the Markdown
        # file is not, so it is skipped rather than counted against the run.
        self.assertEqual(result.indexed_files, 1)
        names = self.archived_names(self.artifacts[-1].read_bytes())
        self.assertIn("graph.json", names)

    def archived_names(self, artifact: bytes) -> list[str]:
        with tarfile.open(fileobj=io.BytesIO(artifact), mode="r") as archive:
            return archive.getnames()

    def test_collecting_the_same_state_twice_produces_the_same_bytes(self) -> None:
        # The manifest binds a digest of the artifact, so two builds of one
        # commit have to agree on the bytes down to the archive metadata.
        self.run_indexer("graphify")
        self.run_indexer("graphify")
        first, second = (artifact.read_bytes() for artifact in self.artifacts)
        self.assertEqual(first, second)

    def test_packing_is_bounded_by_the_archive_and_not_by_the_file_sizes(self) -> None:
        """Empty files are not free: their headers are bytes this process holds.

        The budget is enforced on the serialized archive as it is written, so
        state whose contents sum to nothing at all is still refused once the
        archive it turns into would exceed what this process may allocate.
        """
        state = self.root / "packed"
        state.mkdir()
        for index in range(16):
            (state / f"node-{index:02d}.bin").write_bytes(b"")
        self.assertEqual(sum(path.stat().st_size for path in state.iterdir()), 0)
        with mock.patch.object(lifecycle, "MAX_ARTIFACT_BYTES", 2048):
            with self.assertRaises(ContextError):
                lifecycle._pack_state(state)

    def test_packing_refuses_more_entries_than_its_budget_allows(self) -> None:
        # Bounded while the names are collected, before anything is archived.
        state = self.root / "entries"
        state.mkdir()
        for index in range(4):
            (state / f"node-{index}.bin").write_bytes(b"x")
        with mock.patch.object(lifecycle, "MAX_ARTIFACT_ENTRIES", 3):
            with self.assertRaises(ContextError):
                lifecycle._pack_state(state)
        self.assertEqual(len(self.archived_names(lifecycle._pack_state(state))), 4)

    def test_a_provider_that_wrote_no_state_publishes_nothing(self) -> None:
        with self.assertRaises(ContextError):
            self.run_indexer("graphify", state_directory="")

    def test_the_output_is_collected_from_the_root_the_pin_actually_writes(self) -> None:
        """``graphify-out/``, not a name this adapter would have preferred.

        The pin builds every output path from ``GRAPHIFY_OUT``, whose default is
        the literal ``graphify-out``, so a collector that only accepted
        ``.graphify``/``.graph`` found nothing after a real run and refused
        every generation the adopted path can produce.
        """
        _, result = self.run_indexer("graphify")
        self.assertEqual(result.completeness, lifecycle.COMPLETE)
        with self.assertRaises(ContextError):
            self.run_indexer("graphify", state_directory=".graphify")

    def test_a_second_output_root_beside_the_real_one_publishes_nothing(self) -> None:
        """Two roots means the provenance of a generation would be a guess."""
        request = self.request()

        def fake_popen(argv, **kwargs):
            for name in (lifecycle._PROVIDER_OUTPUT_DIRECTORY, ".graphify"):
                written = request.source_root / name
                written.mkdir(exist_ok=True)
                (written / "graph.json").write_text("{}", encoding="utf-8")
            return FakeChild()

        with stand_in_containment(("/sandbox",)):
            indexer = lifecycle.subprocess_indexer("graphify", repository=self.repository, pin=PIN)
            with mock.patch.object(subprocess, "Popen", fake_popen):
                with self.assertRaises(ContextError):
                    indexer(request)

    def test_a_symlinked_output_root_publishes_nothing(self) -> None:
        """A link names a directory outside the copy; the boundary is the copy."""
        request = self.request()
        elsewhere = Path(tempfile.mkdtemp(dir=self.root))
        (elsewhere / "graph.json").write_text("{}", encoding="utf-8")

        def fake_popen(argv, **kwargs):
            (request.source_root / lifecycle._PROVIDER_OUTPUT_DIRECTORY).symlink_to(elsewhere)
            return FakeChild()

        with stand_in_containment(("/sandbox",)):
            indexer = lifecycle.subprocess_indexer("graphify", repository=self.repository, pin=PIN)
            with mock.patch.object(subprocess, "Popen", fake_popen):
                with self.assertRaises(ContextError):
                    indexer(request)

    def test_an_output_root_without_a_graph_document_publishes_nothing(self) -> None:
        request = self.request()

        def fake_popen(argv, **kwargs):
            written = request.source_root / lifecycle._PROVIDER_OUTPUT_DIRECTORY
            written.mkdir(exist_ok=True)
            (written / "manifest.json").write_text("{}", encoding="utf-8")
            return FakeChild()

        with stand_in_containment(("/sandbox",)):
            indexer = lifecycle.subprocess_indexer("graphify", repository=self.repository, pin=PIN)
            with mock.patch.object(subprocess, "Popen", fake_popen):
                with self.assertRaises(ContextError):
                    indexer(request)

    def test_a_successful_run_with_requeued_entries_is_partial(self) -> None:
        """The defect the clean-room run recorded, in the shape the pin writes it.

        A repeat that exits zero in 1.63 s having requeued 54 entries has not
        built a complete graph. The pin records a requeue by blanking the row's
        hashes -- ``clear_ast`` does exactly that for an extractor error or an
        anomalous zero-node extract -- so a blank ``ast_hash`` is the evidence,
        not a ``requeued`` counter the pinned manifest has never carried.
        """
        requeued = {CODE_INPUT: {"mtime": 1.0, "seen": 2.0, "ast_hash": "", "semantic_hash": ""}}
        _, result = self.run_indexer("graphify", report=requeued)
        self.assertEqual(result.completeness, lifecycle.PARTIAL)
        self.assertIn("1 code files unprocessed or requeued", " ".join(result.notes))
        self.assertEqual(result.indexed_files, 0)

    def test_a_code_input_the_manifest_never_names_is_partial(self) -> None:
        """Silence about a file is not a claim that it was indexed."""
        _, result = self.run_indexer("graphify", report={})
        self.assertEqual(result.completeness, lifecycle.PARTIAL)
        self.assertIn("does not account for 1 code files", " ".join(result.notes))

    def test_a_non_code_input_is_skipped_rather_than_counted_against_the_run(self) -> None:
        """The denominator is the pin's own code set, not every tracked file.

        ``docs/guide.md`` is deterministically not code to this pin, so a run
        that never touches it is still complete. Holding a correct run to every
        tracked documentation file would make it permanently partial.
        """
        _, result = self.run_indexer("graphify")
        self.assertEqual(result.completeness, lifecycle.COMPLETE)
        self.assertNotIn(DOC_INPUT, json.dumps(FINISHED_MANIFEST))

    def test_a_malformed_manifest_record_is_partial_rather_than_complete(self) -> None:
        """A row this adapter cannot read is indistinguishable from a failure."""
        malformed = (
            {CODE_INPUT: "not a row"},
            {CODE_INPUT: {"ast_hash": "a" * 32}},
            {CODE_INPUT: manifest_row("A" * 32)},
            {CODE_INPUT: manifest_row("short")},
            {CODE_INPUT: dict(manifest_row(), ast_hash=None)},
        )
        for report in malformed:
            with self.subTest(report=report):
                _, result = self.run_indexer("graphify", report=report)
                self.assertEqual(result.completeness, lifecycle.PARTIAL)
                self.assertTrue(result.notes)

    def test_a_manifest_listing_every_code_input_with_a_hash_is_complete(self) -> None:
        """Hashes prove processed bytes, which is what completeness claims.

        Nothing else upgrades a run: the exit status is zero in every case here,
        and the graph document is ``{}`` -- an empty graph with every input
        stamped is a complete read, and a full graph with one input unstamped is
        not. The hash has to be *this* input's, which is the next test.
        """
        _, result = self.run_indexer("graphify", report={CODE_INPUT: manifest_row()})
        self.assertEqual(result.completeness, lifecycle.COMPLETE)
        self.assertEqual(result.indexed_files, 1)

    def test_a_hash_that_is_not_this_input_s_bytes_is_partial(self) -> None:
        """A hash-shaped string is not a hash of what the provider was given.

        ``b`` repeated is well formed by every rule the old check applied, and it
        is not the digest of ``src/app.py``. A row like it is what a manifest
        carried over from another tree or resumed from a cache looks like, so it
        must not count as work done on these bytes.
        """
        _, result = self.run_indexer("graphify", report={CODE_INPUT: manifest_row("b" * 32)})
        self.assertEqual(result.completeness, lifecycle.PARTIAL)
        self.assertIn("not the bytes it was given", " ".join(result.notes))
        self.assertEqual(result.indexed_files, 0)

    def test_the_expected_digest_is_taken_before_the_provider_runs(self) -> None:
        """The comparison is against what this build handed over, not leavings.

        The stand-in rewrites ``src/app.py`` while it "runs" and stamps the
        manifest with the digest of what it wrote. Read after the fact, that
        agrees with itself; read before the launch, as it is, it does not.
        """
        request = self.request()
        replacement = b"def main():\n    return 1\n"
        stamped = hashlib.md5(replacement, usedforsecurity=False).hexdigest()

        def fake_popen(argv, **kwargs):
            request.source_root.joinpath(*CODE_INPUT.split("/")).write_bytes(replacement)
            written = request.source_root / lifecycle._PROVIDER_OUTPUT_DIRECTORY
            written.mkdir(exist_ok=True)
            (written / "graph.json").write_text("{}", encoding="utf-8")
            (written / "manifest.json").write_text(
                json.dumps({CODE_INPUT: manifest_row(stamped)}), encoding="utf-8"
            )
            return FakeChild()

        with stand_in_containment(("/sandbox",)):
            indexer = lifecycle.subprocess_indexer("graphify", repository=self.repository, pin=PIN)
            with mock.patch.object(subprocess, "Popen", fake_popen):
                result = indexer(request)
        self.assertEqual(result.completeness, lifecycle.PARTIAL)
        self.assertIn("not the bytes it was given", " ".join(result.notes))

    def test_a_code_input_the_copy_does_not_hold_cannot_be_counted(self) -> None:
        """An unreadable input is a row this build cannot check, so it is partial.

        Not an error: the census is the denominator and the copy is the
        evidence, and a build that lost one of the two states that rather than
        believing the provider's row on its own word.
        """
        result = lifecycle._read_completeness(
            {CODE_INPUT: manifest_row()}, census_of(CODE_INPUT), {}
        )
        self.assertEqual(result.completeness, lifecycle.PARTIAL)
        self.assertIn("could not re-read 1 code files", " ".join(result.notes))
        self.assertEqual(result.indexed_files, 0)

    def test_a_named_package_manifest_is_in_the_denominator(self) -> None:
        """``classify_file`` routes these by filename before any suffix class.

        ``.toml`` is not a code extension, so an extension-only denominator
        drops ``pyproject.toml`` entirely: the provider could fail on it while
        ``src/app.py`` alone let the run claim it was complete. Every name the
        pin's ``PACKAGE_MANIFEST_NAMES`` carries is checked, including the
        mixed-case spellings the repositories that use them actually commit.
        """
        for name in (
            "pyproject.toml", "Cargo.toml", "go.mod", "pom.xml", "apm.yml", "apm.yaml",
        ):
            with self.subTest(name=name):
                inputs = lifecycle._provider_inputs(census_of(CODE_INPUT, name))
                self.assertIn(name, inputs.dispatched)
                self.assertEqual(inputs.unsupported, frozenset())
                result = lifecycle._read_completeness(
                    FINISHED_MANIFEST,
                    census_of(CODE_INPUT, name),
                    {CODE_INPUT: CODE_INPUT_DIGEST},
                    inputs,
                )
                self.assertEqual(result.completeness, lifecycle.PARTIAL)
                self.assertIn("does not account for 1 code files", " ".join(result.notes))

    def test_a_shebang_script_without_a_suffix_is_in_the_denominator(self) -> None:
        """The pin routes extensionless files by their first line, so this does.

        Both halves matter: a supported interpreter is a dispatched input whose
        absence from the manifest keeps the run partial, and one the pin has no
        extractor for is dispatched *and* reported as unsupported rather than
        counted as work.
        """
        root = self.root / "copy"
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "devctl").write_bytes(b"#!/usr/bin/env python3\nprint(1)\n")
        (root / "bin" / "report").write_bytes(b"#!/usr/bin/perl\nprint 1;\n")
        (root / "bin" / "notes").write_bytes(b"plain text, no shebang\n")
        (root / "bin" / "packed").write_bytes(b"#!/usr/bin/env -S python3 -u\n")
        inputs = lifecycle._provider_inputs(
            census_of("bin/devctl", "bin/report", "bin/notes", "bin/packed"), root
        )
        self.assertEqual(
            set(inputs.dispatched), {"bin/devctl", "bin/report"}
        )
        # perl is code to ``detect`` and has no entry in ``_SHEBANG_DISPATCH``.
        self.assertEqual(inputs.unsupported, frozenset({"bin/report"}))
        # No shebang is a decision, not a refusal: the pin would not call it code.
        self.assertNotIn("bin/notes", inputs.unclassified)
        # ``env -S`` is the option-carrying form this adapter declines to guess at.
        self.assertEqual(inputs.unclassified, ("bin/packed",))

    def test_an_input_that_cannot_be_classified_keeps_the_run_partial(self) -> None:
        """Unknown is not the same as not-code, and must not read as coverage."""
        result = lifecycle._read_completeness(
            FINISHED_MANIFEST,
            census_of(CODE_INPUT),
            {CODE_INPUT: CODE_INPUT_DIGEST},
            lifecycle._ProviderInputs(
                dispatched=(CODE_INPUT,), unclassified=("bin/packed",)
            ),
        )
        self.assertEqual(result.completeness, lifecycle.PARTIAL)
        self.assertIn("could not classify 1 tracked inputs", " ".join(result.notes))

    def test_unsupported_dispatch_is_counted_apart_from_indexed_files(self) -> None:
        """A stamped row proves read bytes, not a supported extraction.

        ``_get_extractor`` returns ``None`` for a code-classified extension with
        no wired extractor, which short-circuits to an empty result carrying
        neither an ``error`` nor a ``skipped`` marker -- so the CLI's
        failed-source rule leaves the row stamped. Counting that as an indexed
        file would report work the provider demonstrably did not do.
        """
        census = census_of(CODE_INPUT, "analysis/model.r")
        digest = hashlib.md5(b"x", usedforsecurity=False).hexdigest()
        result = lifecycle._read_completeness(
            {CODE_INPUT: manifest_row(), "analysis/model.r": manifest_row(digest)},
            census,
            {CODE_INPUT: CODE_INPUT_DIGEST, "analysis/model.r": digest},
            lifecycle._provider_inputs(census),
        )
        self.assertEqual(result.completeness, lifecycle.COMPLETE)
        self.assertEqual(result.indexed_files, 1)
        self.assertEqual(result.unsupported_inputs, 1)

    def test_a_matlab_dot_m_is_dispatched_but_is_not_an_indexed_file(self) -> None:
        """``.m`` is the one dispatch the pin decides from the bytes (#1702).

        The suffix table maps ``.m`` to the Objective-C extractor, but
        ``_get_extractor`` returns ``None`` for a ``.m`` carrying no
        Objective-C directive rather than force-parsing MATLAB through the ObjC
        grammar. The row is stamped all the same -- that short circuit carries
        neither marker the failed-source rule looks for -- so the static table
        difference cannot see it and a stamped row alone would report work the
        provider demonstrably did not do. An Objective-C file beside it is a
        real extraction and still has to count.
        """
        root = self.root / "objc"
        (root / "src").mkdir(parents=True)
        sources = {
            "src/solver.m": b"function y = f(x)\n  y = x + 1;\nend\n",
            "src/Thing.m": b'#import "Thing.h"\n@implementation Thing\n@end\n',
        }
        for path, body in sources.items():
            (root / path).write_bytes(body)
        census = census_of(*sources)
        inputs = lifecycle._provider_inputs(census, root)
        self.assertEqual(set(inputs.dispatched), set(sources))
        self.assertEqual(inputs.unsupported, frozenset({"src/solver.m"}))
        self.assertEqual(inputs.unclassified, ())
        digests = {
            path: hashlib.md5(body, usedforsecurity=False).hexdigest()
            for path, body in sources.items()
        }
        result = lifecycle._read_completeness(
            {path: manifest_row(digest) for path, digest in digests.items()},
            census,
            digests,
            inputs,
        )
        self.assertEqual(result.completeness, lifecycle.COMPLETE)
        self.assertEqual(result.indexed_files, 1)
        self.assertEqual(result.unsupported_inputs, 1)

    def test_a_dot_m_the_copy_cannot_be_read_for_stays_unclassified(self) -> None:
        """Which way the pin dispatched it is unknown, so the run stays partial.

        The pin's own sniff answers "not Objective-C" when its read fails, but
        that is a statement about its read. This adapter failing to read the
        same bytes proves nothing, and guessing either way would either excuse a
        real extraction or invent an unsupported one.
        """
        census = census_of("src/solver.m")
        inputs = lifecycle._provider_inputs(census, self.root / "absent")
        self.assertEqual(inputs.dispatched, ("src/solver.m",))
        self.assertEqual(inputs.unsupported, frozenset())
        self.assertEqual(inputs.unclassified, ("src/solver.m",))
        digest = hashlib.md5(b"function y = f(x)\n", usedforsecurity=False).hexdigest()
        result = lifecycle._read_completeness(
            {"src/solver.m": manifest_row(digest)},
            census,
            {"src/solver.m": digest},
            inputs,
        )
        self.assertEqual(result.completeness, lifecycle.PARTIAL)
        self.assertIn("could not classify 1 tracked inputs", " ".join(result.notes))

    def test_an_unsupported_extension_still_has_to_be_accounted_for(self) -> None:
        """Reported, not excused: an absent row for one is still partial."""
        census = census_of(CODE_INPUT, "web/view.ejs")
        result = lifecycle._read_completeness(
            FINISHED_MANIFEST,
            census,
            {CODE_INPUT: CODE_INPUT_DIGEST},
            lifecycle._provider_inputs(census),
        )
        self.assertEqual(result.completeness, lifecycle.PARTIAL)
        self.assertIn("does not account for 1 code files", " ".join(result.notes))
        self.assertEqual(result.unsupported_inputs, 0)

    def test_two_tracked_names_that_differ_only_by_normalization_stay_partial(self) -> None:
        """One input's success must never stand in as proof for another's.

        ``src/café.py`` spelled with U+00E9 and the same name spelled ``e`` plus
        U+0301 are two Git entries, two blobs and two files, and a Linux
        checkout carries both at once. Give them identical bytes -- so their
        expected digests are identical too and only the name can tell the rows
        apart -- then fail one extraction and stamp the other. Folded onto a
        shared key, the stamped row overwrites the blank one and both inputs
        read as processed; held apart, neither is counted and the run is what it
        actually was. Both census orders and both manifest orders, because a
        fix that merely preferred the first or the last colliding row would pass
        one of them.
        """
        for census_order in ((NFC_INPUT, NFD_INPUT), (NFD_INPUT, NFC_INPUT)):
            for rows_order in (census_order, census_order[::-1]):
                with self.subTest(census=census_order, manifest=rows_order):
                    census = census_of(*census_order)
                    result = lifecycle._read_completeness(
                        {
                            rows_order[0]: manifest_row(""),
                            rows_order[1]: manifest_row(CODE_INPUT_DIGEST),
                        },
                        census,
                        dict.fromkeys(census_order, CODE_INPUT_DIGEST),
                        lifecycle._provider_inputs(census),
                    )
                    self.assertEqual(result.completeness, lifecycle.PARTIAL)
                    self.assertEqual(result.indexed_files, 0)
                    self.assertIn("Unicode normalization", " ".join(result.notes))

    def test_colliding_tracked_names_with_different_bytes_stay_partial(self) -> None:
        """The digest map collapses the same way the rows do, so it is checked too.

        Different content gives the two inputs different expected digests, and a
        map keyed on their shared normal form holds one of them for both. The
        row that survives then agrees with whichever digest survived, which is a
        comparison between two statements about one file and no statement at all
        about the other.
        """
        other = hashlib.md5(b"def other():\n    return 1\n", usedforsecurity=False).hexdigest()
        census = census_of(NFC_INPUT, NFD_INPUT)
        result = lifecycle._read_completeness(
            {NFC_INPUT: manifest_row(CODE_INPUT_DIGEST), NFD_INPUT: manifest_row(other)},
            census,
            {NFC_INPUT: CODE_INPUT_DIGEST, NFD_INPUT: other},
            lifecycle._provider_inputs(census),
        )
        self.assertEqual(result.completeness, lifecycle.PARTIAL)
        self.assertEqual(result.indexed_files, 0)
        self.assertIn("Unicode normalization", " ".join(result.notes))

    def test_a_collapsed_manifest_cannot_hide_a_collision_in_the_census(self) -> None:
        """The census is the immutable evidence that there were two inputs.

        A provider that wrote one row for the pair leaves nothing in its own
        output to say a second file existed. The denominator is not its output:
        it is the tracked census taken before the launch, so the missing input
        is visible whether or not the manifest admits to it.
        """
        census = census_of(NFC_INPUT, NFD_INPUT)
        result = lifecycle._read_completeness(
            {NFC_INPUT: manifest_row(CODE_INPUT_DIGEST)},
            census,
            dict.fromkeys((NFC_INPUT, NFD_INPUT), CODE_INPUT_DIGEST),
            lifecycle._provider_inputs(census),
        )
        self.assertEqual(result.completeness, lifecycle.PARTIAL)
        self.assertEqual(result.indexed_files, 0)

    def test_one_tracked_name_still_matches_a_normalized_manifest_key(self) -> None:
        """The macOS case normalization was for, which has to keep working.

        A single tracked name whose copy hands the provider a canonically
        equivalent spelling is one input and one row. There is nothing to
        confuse it with, so it matches and the run is complete -- in both
        directions, because which spelling Git holds and which the filesystem
        returns are independent.
        """
        for tracked, written in ((NFD_INPUT, NFC_INPUT), (NFC_INPUT, NFD_INPUT)):
            with self.subTest(tracked=tracked):
                census = census_of(tracked)
                result = lifecycle._read_completeness(
                    {written: manifest_row(CODE_INPUT_DIGEST)},
                    census,
                    {tracked: CODE_INPUT_DIGEST},
                    lifecycle._provider_inputs(census),
                )
                self.assertEqual(result.completeness, lifecycle.COMPLETE)
                self.assertEqual(result.indexed_files, 1)

    def test_a_manifest_key_spelled_exactly_is_that_input_s_own_record(self) -> None:
        """Exact identity is never reached past for a folded near-match.

        Both spellings are present as keys and only one of them is this input's
        name. The blank row beside it is about some other file, and a build that
        resolved by normal form could read either one as the answer.
        """
        census = census_of(NFD_INPUT)
        digests = {NFD_INPUT: CODE_INPUT_DIGEST}
        inputs = lifecycle._provider_inputs(census)
        stamped = lifecycle._read_completeness(
            {NFC_INPUT: manifest_row(""), NFD_INPUT: manifest_row(CODE_INPUT_DIGEST)},
            census, digests, inputs,
        )
        self.assertEqual(stamped.completeness, lifecycle.COMPLETE)
        self.assertEqual(stamped.indexed_files, 1)
        blank = lifecycle._read_completeness(
            {NFC_INPUT: manifest_row(CODE_INPUT_DIGEST), NFD_INPUT: manifest_row("")},
            census, digests, inputs,
        )
        self.assertEqual(blank.completeness, lifecycle.PARTIAL)
        self.assertEqual(blank.indexed_files, 0)
        self.assertIn("unprocessed or requeued", " ".join(blank.notes))

    def test_two_manifest_keys_folding_onto_one_input_are_not_resolved(self) -> None:
        """A collision can be the provider's alone, and it is refused the same way.

        ``U+212B`` (ANGSTROM SIGN) and ``A`` plus ``U+030A`` both fold onto the
        ``U+00C5`` the census holds, and neither is spelled the way the tracked
        path is. Two candidate records and no exact one is two statements this
        build cannot attribute to its single input.
        """
        # Escaped, because all three names render identically and a reader
        # cannot otherwise tell which line is which.
        tracked = "src/Ångstrom.py"
        legacy = "src/Ångstrom.py"
        decomposed = "src/Ångstrom.py"
        # The precondition this test is about, asserted rather than assumed.
        self.assertEqual(
            {unicodedata.normalize("NFC", key) for key in (legacy, decomposed)},
            {unicodedata.normalize("NFC", tracked)},
        )
        self.assertNotIn(tracked, (legacy, decomposed))
        census = census_of(tracked)
        result = lifecycle._read_completeness(
            {legacy: manifest_row(""), decomposed: manifest_row(CODE_INPUT_DIGEST)},
            census,
            {tracked: CODE_INPUT_DIGEST},
            lifecycle._provider_inputs(census),
        )
        self.assertEqual(result.completeness, lifecycle.PARTIAL)
        self.assertEqual(result.indexed_files, 0)
        self.assertIn("more than one candidate record", " ".join(result.notes))

    def test_distinct_unicode_names_that_do_not_fold_together_are_unaffected(self) -> None:
        """The refusal is about canonical equivalence, not about non-ASCII names."""
        naive = "src/naïve.py"
        census = census_of(NFC_INPUT, naive)
        result = lifecycle._read_completeness(
            {NFC_INPUT: manifest_row(CODE_INPUT_DIGEST), naive: manifest_row(CODE_INPUT_DIGEST)},
            census,
            dict.fromkeys((NFC_INPUT, naive), CODE_INPUT_DIGEST),
            lifecycle._provider_inputs(census),
        )
        self.assertEqual(result.completeness, lifecycle.COMPLETE)
        self.assertEqual(result.indexed_files, 2)

    def test_input_digests_are_keyed_by_the_exact_tracked_path(self) -> None:
        """What the copy was read for is recorded under the name Git holds.

        One file, one spelling, so this runs on any filesystem: the point is the
        key, not a dual-name checkout. A map keyed on the normal form would
        answer to a different tracked path than the one it was read for, and the
        pre-launch digest is the only thing a manifest row is checked against.
        The normalized manifest key beside it still resolves, which is the macOS
        compatibility this keeps.
        """
        root = self.root / "digests"
        (root / "src").mkdir(parents=True)
        (root / NFD_INPUT).write_bytes(FIXTURE_INPUTS[CODE_INPUT])
        census = census_of(NFD_INPUT)
        digests = lifecycle._materialized_digests(root, census)
        self.assertEqual(digests, {NFD_INPUT: CODE_INPUT_DIGEST})
        result = lifecycle._read_completeness(
            {NFC_INPUT: manifest_row(CODE_INPUT_DIGEST)},
            census,
            digests,
            lifecycle._provider_inputs(census),
        )
        self.assertEqual(result.completeness, lifecycle.COMPLETE)
        self.assertEqual(result.indexed_files, 1)

    def test_a_request_without_a_census_cannot_be_complete(self) -> None:
        """There is no denominator, so there is no coverage claim to make."""
        self.assertEqual(
            lifecycle._read_completeness(FINISHED_MANIFEST, None).completeness, lifecycle.PARTIAL
        )

    def test_a_build_that_recorded_no_input_digests_cannot_be_complete(self) -> None:
        """Without the immutable bytes there is nothing to check a row against."""
        result = lifecycle._read_completeness(FINISHED_MANIFEST, census_of(CODE_INPUT), None)
        self.assertEqual(result.completeness, lifecycle.PARTIAL)
        self.assertIn("no input digests", " ".join(result.notes))

    def test_a_run_that_left_no_manifest_is_partial_rather_than_complete(self) -> None:
        # Exit status zero is not completion evidence. Absent evidence resolves
        # to the state ``graph_status`` refuses, not the one it accepts.
        _, result = self.run_indexer("graphify", report=None)
        self.assertEqual(result.completeness, lifecycle.PARTIAL)

    def test_an_unparseable_manifest_is_partial_rather_than_complete(self) -> None:
        request = self.request()

        def fake_popen(argv, **kwargs):
            written = request.source_root / lifecycle._PROVIDER_OUTPUT_DIRECTORY
            written.mkdir(exist_ok=True)
            (written / "graph.json").write_text("{}", encoding="utf-8")
            (written / "manifest.json").write_bytes(b"{not json")
            return FakeChild()

        with stand_in_containment(("/sandbox",)):
            indexer = lifecycle.subprocess_indexer("graphify", repository=self.repository, pin=PIN)
            with mock.patch.object(subprocess, "Popen", fake_popen):
                result = indexer(request)
        self.assertEqual(result.completeness, lifecycle.PARTIAL)

    def test_an_oversized_manifest_is_refused_without_being_read_whole(self) -> None:
        """Provider output is unbounded input; the read is bounded at the stream.

        Slicing after ``read_bytes()`` would have allocated the whole document
        first, so the assertion is not only that publication is refused:
        nothing in the collection path may read a provider file whole.
        """
        request = self.request()
        oversized = b" " * (lifecycle.MAX_PROVIDER_MANIFEST_BYTES + 1)

        def fake_popen(argv, **kwargs):
            written = request.source_root / lifecycle._PROVIDER_OUTPUT_DIRECTORY
            written.mkdir(exist_ok=True)
            (written / "graph.json").write_text("{}", encoding="utf-8")
            (written / "manifest.json").write_bytes(oversized)
            return FakeChild()

        def refuse_whole_file_read(self: Path) -> bytes:
            raise AssertionError(f"{self} was read whole")

        with stand_in_containment(("/sandbox",)):
            indexer = lifecycle.subprocess_indexer("graphify", repository=self.repository, pin=PIN)
            with mock.patch.object(subprocess, "Popen", fake_popen):
                with mock.patch.object(Path, "read_bytes", refuse_whole_file_read):
                    with self.assertRaisesRegex(ContextError, "provider manifest exceeds its byte budget"):
                        indexer(request)
        self.assertFalse(request.output_path.exists())

    def test_repository_sized_manifest_preserves_coverage_and_hash_checks(self) -> None:
        paths = [f"src/components/component_{index:04d}.tsx" for index in range(3000)]
        digest = hashlib.md5(b"x", usedforsecurity=False).hexdigest()
        manifest = {path: manifest_row(digest) for path in paths}
        raw = json.dumps(manifest).encode()
        self.assertGreater(len(raw), lifecycle.MAX_MANIFEST_BYTES)
        self.assertLess(len(raw), lifecycle.MAX_PROVIDER_MANIFEST_BYTES)
        directory = self.root / "provider-output"
        directory.mkdir()
        path = directory / "manifest.json"
        path.write_bytes(raw)
        census = census_of(*paths)
        digests = dict.fromkeys(paths, digest)
        parsed = lifecycle._provider_manifest(directory)
        result = lifecycle._read_completeness(parsed, census, digests)
        self.assertEqual(result.completeness, lifecycle.COMPLETE)
        self.assertEqual(result.indexed_files, len(paths))
        for change in ("missing", "mismatch", "malformed"):
            with self.subTest(change=change):
                altered = dict(manifest)
                if change == "missing":
                    del altered[paths[-1]]
                elif change == "mismatch":
                    altered[paths[-1]] = manifest_row("0" * 32)
                else:
                    altered[paths[-1]] = {}
                path.write_text(json.dumps(altered), encoding="utf-8")
                result = lifecycle._read_completeness(
                    lifecycle._provider_manifest(directory), census, digests
                )
                self.assertEqual(result.completeness, lifecycle.PARTIAL)

    def test_provider_manifest_byte_boundary_is_separate_and_stream_bounded(self) -> None:
        directory = self.root / "provider-output"
        directory.mkdir()
        (directory / "manifest.json").touch()
        for length in (63, 64, 65):
            with self.subTest(length=length):
                stream = io.BytesIO(b"{}" + b" " * (length - 2))
                with mock.patch.object(lifecycle, "MAX_PROVIDER_MANIFEST_BYTES", 64):
                    with mock.patch.object(Path, "open", return_value=stream):
                        with mock.patch.object(stream, "read", wraps=stream.read) as read:
                            if length <= 64:
                                self.assertEqual(lifecycle._provider_manifest(directory), {})
                            else:
                                with self.assertRaisesRegex(ContextError, "provider manifest exceeds"):
                                    lifecycle._provider_manifest(directory)
                            read.assert_called_once_with(65)
        self.assertEqual(lifecycle.MAX_MANIFEST_BYTES, 262_144)

    def test_extraction_refuses_to_run_over_pre_existing_provider_state(self) -> None:
        """State that predates the run is a cache, and would be collected as output.

        The census already keeps committed provider state out of the copy, so
        this is the second check rather than the only one -- the source root is
        an argument, and everything after the run treats what it finds there as
        freshly produced.
        """
        request = self.request()
        (request.source_root / ".graphify").mkdir()
        (request.source_root / ".graphify" / "cache.json").write_text("{}", encoding="utf-8")
        launched: list[list[str]] = []

        def fake_popen(argv, **kwargs):
            launched.append(list(argv))
            return FakeChild()

        with stand_in_containment(("/sandbox",)):
            indexer = lifecycle.subprocess_indexer("graphify", repository=self.repository, pin=PIN)
            with mock.patch.object(subprocess, "Popen", fake_popen):
                with self.assertRaises(ContextError):
                    indexer(request)
        self.assertEqual(launched, [])
        self.assertFalse(request.output_path.exists())

    def test_an_overrun_is_stopped_before_it_is_reported_as_one(self) -> None:
        """The error arrives after the group is stopped, not before.

        ``build_graph`` deletes the scratch directory as soon as the adapter
        raises. If the report came first, a worker that outlived the timeout
        would still be writing into a directory being removed underneath it.
        """
        request = self.request()
        order: list[str] = []

        def fake_popen(argv, **kwargs):
            return FakeChild(overruns=True)

        def record_termination(child, group) -> None:
            order.append("stopped")

        with stand_in_containment(("/sandbox",)):
            indexer = lifecycle.subprocess_indexer("graphify", repository=self.repository, pin=PIN)
            with mock.patch.object(subprocess, "Popen", fake_popen):
                with mock.patch.object(lifecycle, "_terminate_process_group", record_termination):
                    with self.assertRaises(ContextError) as raised:
                        indexer(request)
                    order.append("reported")
        self.assertEqual(order, ["stopped", "reported"])
        self.assertIn("time budget", str(raised.exception))
        self.assertFalse(request.output_path.exists())

    def test_a_host_without_a_sandbox_refuses_to_launch_a_provider(self) -> None:
        with no_containment():
            with self.assertRaises(ContextError):
                lifecycle.subprocess_indexer("graphify", repository=self.repository, pin=PIN)

    def test_a_relative_provider_path_binds_to_the_invocation_directory(self) -> None:
        # The child runs in the materialized copy, so a relative path left
        # unresolved would be looked up there instead of where it is installed.
        installed = self.root / "venv" / "bin"
        installed.mkdir(parents=True)
        provider = installed / "graphify"
        provider.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        provider.chmod(0o700)
        previous = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        argv = self.launched_argv(os.path.join("venv", "bin", "graphify"))
        self.assertEqual(argv[2], str(provider))

    def test_a_bare_command_name_is_resolved_once_to_an_absolute_path(self) -> None:
        """One lookup, kept, rather than a name the launch looks up again."""
        self.assertEqual(lifecycle._resolved_executable("graphify"), str(self.provider))

    def test_a_bare_name_on_a_relative_PATH_entry_binds_to_the_invocation_directory(self) -> None:
        """The finding: ``PATH=provider-venv/bin`` names two directories.

        A relative ``PATH`` entry is resolved against whoever is looking, and
        the launch looks from the materialized copy rather than from where the
        operator invoked. Containment was drawn around the install this process
        found while the child searched somewhere else, so a correctly installed
        provider never launched -- and a repository carrying that same relative
        path would have answered the child's search with a tracked file, which
        is a build executing content it was only meant to read.

        Both hazards are arranged at once: the provider is installed under the
        invocation directory, and a *different* executable of the same name is
        planted at the same relative path inside the materialized copy.
        """
        installed = self.root / "invoked-from" / "provider-venv" / "bin"
        installed.mkdir(parents=True)
        provider = installed / "graphify"
        provider.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        provider.chmod(0o700)
        previous = Path.cwd()
        os.chdir(self.root / "invoked-from")
        self.addCleanup(os.chdir, previous)
        request = self.request()
        decoy = request.source_root / "provider-venv" / "bin"
        decoy.mkdir(parents=True)
        (decoy / "graphify").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        (decoy / "graphify").chmod(0o700)
        with mock.patch.dict(os.environ, {"PATH": os.path.join("provider-venv", "bin")}):
            resolved = lifecycle._resolved_executable("graphify")
        self.assertEqual(resolved, str(provider))
        self.assertNotEqual(resolved, str(decoy / "graphify"))

    def test_a_bare_name_that_is_on_no_PATH_entry_is_refused(self) -> None:
        with mock.patch.dict(os.environ, {"PATH": str(self.root / "empty")}):
            with self.assertRaises(ContextError):
                lifecycle._resolved_executable("graphify")

    def test_an_unnamed_provider_is_refused(self) -> None:
        with self.assertRaises(ContextError):
            lifecycle._resolved_executable("")


class ProviderExposureFixture(TemporaryWorkspace):
    """Shared scaffolding for the two halves of the provider exposure rule."""

    def script(self, path: Path, *, venv: bool = False, config: str | None = None) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        if venv or config is not None:
            (path.parent.parent / "pyvenv.cfg").write_text(
                "home = /usr/bin\n" if config is None else config, encoding="utf-8"
            )
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o700)
        return path

    def interpreter(self, prefix: Path) -> Path:
        """A base installation the way a separately installed Python really looks."""
        (prefix / "bin").mkdir(parents=True, exist_ok=True)
        (prefix / "lib").mkdir(parents=True, exist_ok=True)
        (prefix / "bin" / "python3").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        return prefix

    def exposure(self, path: Path) -> tuple[str, ...]:
        return lifecycle._provider_read_paths(str(path), repository=self.repository)


class ProviderExposureTests(ProviderExposureFixture):
    """What the sandbox is told to make readable for the provider itself.

    The exposure used to be the executable's parent and grandparent, which is a
    guess about a layout rather than knowledge of one. These hold the rule to
    the layouts where that guess was widest: a script in a home directory, a
    script directly under a top-level prefix, and a provider living inside the
    checkout being indexed.
    """

    def test_a_pinned_virtual_environment_exposes_that_environment_and_no_more(self) -> None:
        environment = self.root / "venv"
        provider = self.script(environment / "bin" / "graphify", venv=True)
        exposed = self.exposure(provider)
        self.assertIn(str(environment), exposed)
        self.assertIn(str(provider), exposed)
        # Neither the directory the environment sits in nor anything above it.
        self.assertNotIn(str(self.root), exposed)
        self.assertNotIn(str(environment.parent), exposed)

    def test_a_script_in_a_home_directory_does_not_expose_the_home_directory(self) -> None:
        """``~/bin/graphify``: the grandparent is the operator's whole home."""
        home = self.root / "home"
        provider = self.script(home / "bin" / "graphify")
        with mock.patch.object(Path, "home", staticmethod(lambda: home)):
            with self.assertRaises(ContextError):
                self.exposure(provider)

    def test_a_script_directly_under_a_top_level_prefix_does_not_expose_the_root(self) -> None:
        """``/opt/graphify``: the grandparent the old heuristic exposed is ``/``.

        Refused on the layout, before the question of how wide the grandparent
        happens to be arises: a directory that is not a script directory beside
        a ``pyvenv.cfg`` is not an install this module can draw a boundary
        around, whatever it contains.
        """
        provider = self.script(self.root / "opt" / "graphify")
        with self.assertRaises(ContextError):
            self.exposure(provider)

    def test_a_provider_inside_the_checkout_does_not_expose_the_working_tree(self) -> None:
        """A proven layout is still refused when the layout is the live checkout.

        This one carries a real ``pyvenv.cfg``, so the layout proof passes and
        the refusal has to come from where the environment *is*: inside the
        repository, whose ignored files are the thing the materialized copy
        exists to keep away from the provider.
        """
        provider = self.script(self.repository / ".venv" / "bin" / "graphify", venv=True)
        with self.assertRaises(ContextError):
            self.exposure(provider)

    def test_a_provider_inside_the_checkout_is_refused_from_a_subdirectory(self) -> None:
        """The refusal is about the checkout, not about the invocation directory.

        ``subprocess_indexer`` is handed whatever ``--repo-path`` was, and the
        default is the current directory. Drawing this boundary around
        ``<checkout>/src`` would leave ``<checkout>/provider-venv`` outside it
        -- the live working tree exposed to the provider for no reason other
        than which directory the operator happened to be standing in.
        """
        provider = self.script(self.repository / "provider-venv" / "bin" / "graphify", venv=True)
        outside = self.script(self.root / "elsewhere-venv" / "bin" / "graphify", venv=True)
        # The identity check is stood in for: what is under test is where the
        # install *is*, and neither of these stand-ins was installed by
        # anything. ``ProviderIdentityTests`` runs that check for real.
        with stand_in_installation(), mock.patch.object(
            lifecycle, "containment_mechanism", lambda: lifecycle.Containment("stand-in", "/sandbox")
        ):
            with self.assertRaises(ContextError):
                lifecycle.subprocess_indexer(
                    str(provider), repository=self.repository / "example_pkg", pin=PIN
                )
            # The positive control: an install outside the checkout is still
            # accepted from the same subdirectory, so the refusal above is
            # about where the provider lives and not about normalizing at all.
            self.assertTrue(
                callable(
                    lifecycle.subprocess_indexer(
                        str(outside), repository=self.repository / "example_pkg", pin=PIN
                    )
                )
            )

    def test_an_environment_that_is_the_home_directory_is_refused(self) -> None:
        home = self.root / "home"
        provider = self.script(home / "bin" / "graphify", venv=True)
        with mock.patch.object(Path, "home", staticmethod(lambda: home)):
            with self.assertRaises(ContextError):
                self.exposure(provider)

    def test_a_provider_in_the_system_runtime_asks_for_no_extra_exposure(self) -> None:
        """Already inside the read-only runtime every child gets.

        Exposing the enclosing prefix would widen that exposure rather than
        narrow it, so nothing but the executable's own spellings is added.
        """
        exposed = lifecycle._provider_read_paths("/bin/sh", repository=self.repository)
        self.assertEqual(set(exposed), {"/bin/sh", os.path.realpath("/bin/sh")})

    def test_a_provider_that_cannot_be_located_is_refused_rather_than_guessed_at(self) -> None:
        with self.assertRaises(ContextError):
            lifecycle._provider_read_paths(
                "code-mower-no-such-provider", repository=self.repository
            )


class ProviderBaseRuntimeTests(ProviderExposureFixture):
    """Whose interpreter gets exposed when the provider was pinned with another.

    The exposure used to name ``sys.base_prefix`` -- the interpreter running
    Code Mower. That is the provider's base runtime only by coincidence, on a
    host where both were installed by the same thing. Pin a provider with a
    ``uv``-managed or otherwise separately installed Python and the child got a
    runtime it does not use exposed and its own left out of its filesystem view
    entirely, which is a correctly pinned install failing every build inside
    the loader.
    """

    def test_the_providers_own_base_interpreter_is_exposed_not_this_processs(self) -> None:
        """The finding, reproduced: a ``uv``-managed base outside every system path."""
        managed = self.interpreter(self.root / "uv" / "python" / "cpython-3.13.1")
        environment = self.root / "venv"
        provider = self.script(
            environment / "bin" / "graphify",
            config=(
                f"home = {managed}/bin\n"
                "implementation = CPython\n"
                f"base-prefix = {managed}\n"
                f"base-exec-prefix = {managed}\n"
                f"base-executable = {managed}/bin/python3\n"
            ),
        )
        exposed = self.exposure(provider)
        self.assertIn(str(managed), exposed)
        # And not the runtime this process happens to be running under, which
        # is what the child was being handed instead of its own.
        outsider = self.interpreter(self.root / "elsewhere" / "python")
        with mock.patch.object(sys, "base_prefix", str(outsider)):
            self.assertNotIn(str(outsider), self.exposure(provider))

    def test_a_standard_library_environment_names_its_base_through_home_alone(self) -> None:
        """``venv`` before 3.11 records ``home`` and nothing else about the base."""
        managed = self.interpreter(self.root / "pythons" / "3.12")
        provider = self.script(
            self.root / "venv" / "bin" / "graphify",
            config=f"home = {managed}/bin\ninclude-system-site-packages = false\n",
        )
        self.assertIn(str(managed), self.exposure(provider))

    def test_a_base_interpreter_in_the_system_runtime_adds_no_exposure(self) -> None:
        """Already readable for every child; naming it again would only widen."""
        environment = self.root / "venv"
        provider = self.script(environment / "bin" / "graphify", config="home = /usr/bin\n")
        self.assertEqual(set(self.exposure(provider)), {str(provider), str(environment)})

    def test_a_base_prefix_that_is_the_home_directory_is_refused(self) -> None:
        """A record read out of a file is not narrower than the same guess."""
        home = self.interpreter(self.root / "home")
        provider = self.script(
            self.root / "venv" / "bin" / "graphify", config=f"base-prefix = {home}\n"
        )
        with mock.patch.object(Path, "home", staticmethod(lambda: home)):
            with self.assertRaises(ContextError):
                self.exposure(provider)

    def test_a_base_prefix_inside_the_checkout_is_refused(self) -> None:
        base = self.interpreter(self.repository / "vendor" / "python")
        provider = self.script(
            self.root / "venv" / "bin" / "graphify", config=f"base-prefix = {base}\n"
        )
        with self.assertRaises(ContextError):
            self.exposure(provider)

    def test_a_stale_record_does_not_sink_a_live_one(self) -> None:
        """A base interpreter moved since creation, with another key still good."""
        managed = self.interpreter(self.root / "pythons" / "3.13")
        provider = self.script(
            self.root / "venv" / "bin" / "graphify",
            config=(
                f"base-prefix = {self.root}/pythons/removed\n"
                f"base-executable = {managed}/bin/python3\n"
            ),
        )
        exposed = self.exposure(provider)
        self.assertIn(str(managed), exposed)
        self.assertNotIn(f"{self.root}/pythons/removed", exposed)

    def test_an_environment_recording_no_usable_base_is_refused(self) -> None:
        """Refused with an instruction rather than built against a guessed runtime.

        Every spelling of the base is absent or stale, so there is nothing to
        expose and no reason to believe a build would work. Failing here names
        the environment; failing later is a ``SIGABRT`` out of the loader.
        """
        provider = self.script(
            self.root / "venv" / "bin" / "graphify",
            config=f"implementation = CPython\nhome = {self.root}/gone/bin\n",
        )
        with self.assertRaises(ContextError):
            self.exposure(provider)

    def test_a_relative_or_unparseable_record_is_not_treated_as_a_path(self) -> None:
        provider = self.script(
            self.root / "venv" / "bin" / "graphify",
            config="base-prefix = ../../etc\nthis line has no separator\n",
        )
        with self.assertRaises(ContextError):
            self.exposure(provider)

    def test_a_base_prefix_that_contains_the_runtime_exposes_no_more_than_the_runtime(self) -> None:
        """``/usr``: the ordinary base for an environment made from system Python.

        Exposing it whole is what the unconditional runtime list used to do by
        another route -- and it carries ``/usr/local``, ``/usr/src``, and
        anything else the host keeps there. A prefix that *contains* the
        read-only runtime is narrowed to the runtime directories inside it, and
        on a prefix like that one those are already what every child gets, so
        the exposure does not grow at all.
        """
        base = self.interpreter(self.root / "system")
        (base / "local" / "src" / "someones-checkout").mkdir(parents=True)
        provider = self.script(
            self.root / "venv" / "bin" / "graphify", config=f"base-prefix = {base}\n"
        )
        runtime = (str(base / "lib"), str(base / "bin"))
        with mock.patch.object(lifecycle, "_SYSTEM_READ_PATHS", runtime):
            exposed = self.exposure(provider)
        self.assertNotIn(str(base), exposed)
        self.assertNotIn(str(base / "local"), exposed)
        # And nothing new: both runtime directories are already exposed to every
        # child, so the narrowing adds no path rather than a narrower one.
        self.assertEqual(
            [path for path in exposed if str(base) in path],
            [],
        )

    def test_a_runtime_directory_the_prefix_holds_but_the_runtime_does_not_is_exposed(self) -> None:
        """The narrowing exposes what is missing, rather than nothing at all.

        A prefix wide enough to contain one runtime path may still hold the
        interpreter's own library directory somewhere the runtime list does not
        name, and a child that cannot read it does not start.
        """
        base = self.interpreter(self.root / "system")
        provider = self.script(
            self.root / "venv" / "bin" / "graphify", config=f"base-prefix = {base}\n"
        )
        with mock.patch.object(lifecycle, "_SYSTEM_READ_PATHS", (str(base / "bin"),)):
            exposed = self.exposure(provider)
        self.assertIn(str(base / "lib"), exposed)
        self.assertNotIn(str(base), exposed)

    def test_an_implausibly_large_config_is_refused_rather_than_read_whole(self) -> None:
        environment = self.root / "venv"
        provider = self.script(environment / "bin" / "graphify", venv=True)
        (environment / "pyvenv.cfg").write_text(
            "# " + "x" * (lifecycle._MAX_VENV_CONFIG_BYTES + 1) + "\n", encoding="utf-8"
        )
        with self.assertRaises(ContextError):
            self.exposure(provider)


class RuntimeExposureTests(ProviderExposureFixture):
    """The read-only runtime every build adds, and who checks it.

    This list used to be ``/usr``, ``/etc`` and ``/Library``, added to every
    exposure unconditionally, which meant the refusals that guard an exposure
    root never saw the set the child was actually confined to: a checkout under
    ``/usr/local/src`` stayed readable beside the materialized copy that exists
    to replace it, and every machine-wide credential under ``/Library`` and
    ``/etc`` with it.
    """

    #: Directories that carry operator data, checkouts, or machine-wide
    #: credentials rather than a runtime. Naming any of them in the runtime list
    #: is the finding, whatever else changes around it.
    FORBIDDEN = (
        "/",
        "/usr",
        "/usr/local",
        "/etc",
        "/private/etc",
        "/Library",
        "/Library/Keychains",
        "/Library/Preferences",
        "/Library/Application Support",
        "/home",
        "/Users",
        "/opt",
        "/var",
        "/private/var",
        "/tmp",
        "/root",
        "/mnt",
        "/media",
        "/srv",
    )

    def test_the_runtime_list_names_runtime_directories_and_not_whole_worlds(self) -> None:
        named = set(lifecycle._SYSTEM_READ_PATHS)
        for forbidden in self.FORBIDDEN:
            self.assertNotIn(forbidden, named)
        for path in lifecycle._SYSTEM_READ_PATHS:
            # Absolute and already normalized: a runtime path is a constant in
            # this module, not something resolved against a caller's directory.
            self.assertTrue(os.path.isabs(path), path)
            self.assertEqual(os.path.normpath(path), path)

    def test_a_runtime_path_that_contains_the_checkout_refuses_the_build(self) -> None:
        """The finding, reproduced against the set rather than against one root.

        Nothing the *caller* asks for is wrong here -- the readable set it
        passes is empty. The runtime list alone puts the live working tree
        inside the child's filesystem view, which is the case no per-root check
        could ever see.
        """
        with mock.patch.object(lifecycle, "_SYSTEM_READ_PATHS", (str(self.root),)):
            with mock.patch.object(
                lifecycle, "containment_mechanism", lambda: lifecycle.Containment("stand-in", "/sandbox")
            ):
                with self.assertRaises(ContextError) as raised:
                    lifecycle.containment_prefix(
                        writable=(self.root / "scratch",),
                        readable=(),
                        repository=self.repository,
                    )
        self.assertIn("checkout", str(raised.exception))

    def test_the_real_runtime_list_is_accepted_on_this_host(self) -> None:
        """The control, and a guard on the list itself.

        A runtime path that is the operator's home, an ancestor of it, or an
        ancestor of an ordinary checkout would refuse every build on this host
        rather than expose anything, so the check needs a positive case on the
        real list: the refusal above must come from the planted path and not
        from something this module ships.
        """
        with mock.patch.object(
            lifecycle, "containment_mechanism", lambda: lifecycle.Containment("stand-in", "/sandbox")
        ):
            with mock.patch.object(lifecycle, "_prefix_for", lambda *_, **__: ("/sandbox",)):
                with mock.patch.object(lifecycle, "_prefix_confines", lambda *_, **__: True):
                    prefix = lifecycle.containment_prefix(
                        writable=(self.root,), readable=(), repository=self.repository
                    )
        self.assertEqual(prefix, ("/sandbox",))

    def test_a_readable_set_reaching_the_home_directory_is_refused(self) -> None:
        home = self.root / "home"
        home.mkdir()
        with mock.patch.object(Path, "home", staticmethod(lambda: home)):
            with mock.patch.object(
                lifecycle, "containment_mechanism", lambda: lifecycle.Containment("stand-in", "/sandbox")
            ):
                with self.assertRaises(ContextError):
                    lifecycle.containment_prefix(
                        writable=(self.root,), readable=(home,), repository=self.repository
                    )


def macho(path: Path, *dependencies: str, filetype: int = 0x6) -> Path:
    """A real 64-bit Mach-O header whose load commands name ``dependencies``.

    A header, not a whole image: the derivation reads ``LC_LOAD_DYLIB`` out of
    the load-command block and nothing else, so a file with a real magic, a real
    command count and real commands exercises exactly the parse under test
    without needing a compiler on the machine running these tests.

    ``filetype`` defaults to ``MH_DYLIB``, which is what every image these tests
    write stands in for. It is a parameter because what a candidate *declares
    itself to be* is now a check, and the refusals need images that declare
    something else.
    """
    commands = b""
    for name in dependencies:
        raw = name.encode("utf-8") + b"\0"
        raw += b"\0" * ((-len(raw)) % 8)
        # cmd=LC_LOAD_DYLIB, cmdsize, name offset, timestamp, versions.
        commands += struct.pack("<6I", 0x0C, 24 + len(raw), 24, 0, 0, 0) + raw
    # magic, cputype, cpusubtype, filetype, ncmds, sizeofcmds, flags, reserved
    header = struct.pack(
        "<8I", 0xFEEDFACF, 0x0100_000C, 0, filetype, len(dependencies), len(commands), 0, 0
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + commands)
    return path


def fat_macho(path: Path, *slices: bytes) -> Path:
    """A universal archive carrying ``slices`` as real Mach-O images."""
    header = struct.pack(">2I", 0xCAFEBABE, len(slices))
    offset = len(header) + 20 * len(slices)
    arches = b""
    body = b""
    for payload in slices:
        arches += struct.pack(">5I", 0x0100_000C, 0, offset + len(body), len(payload), 0)
        body += payload
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + arches + body)
    return path


class LinkedRuntimeLibraryTests(ProviderExposureFixture):
    """Shared libraries the exposed runtime links to from outside the exposure.

    A pinned provider's environment and the base interpreter it was created from
    were exposed as prefixes, and that was taken to be the whole runtime. On a
    host whose interpreter came from a package manager it is not: CPython's
    ``_ssl`` extension is linked against an OpenSSL under the *manager's* prefix,
    and Graphify imports ``ssl`` during start-up even for a code-only
    extraction, so under this boundary the provider aborted before it scanned
    anything.

    These hold the repair to the shape it has to have: the dependency is derived
    from the images themselves rather than named here, what is exposed is a
    library file rather than the manager's prefix, every added path goes through
    the same refusals as any other exposure, and Linux is untouched.
    """

    def derive(self, *prefixes: Path) -> tuple[str, ...]:
        with mock.patch.object(sys, "platform", "darwin"):
            return lifecycle._linked_runtime_libraries(
                list(prefixes), covered=list(prefixes), repository=self.repository
            )

    def library(self, path: Path, *dependencies: str) -> Path:
        return macho(path, *dependencies)

    def test_a_library_outside_the_exposure_is_added_as_a_file(self) -> None:
        brew = self.root / "brew" / "Cellar" / "openssl@3" / "3.6.3" / "lib"
        libssl = self.library(brew / "libssl.3.dylib")
        prefix = self.root / "python"
        self.library(prefix / "lib-dynload" / "_ssl.so", str(libssl))
        derived = self.derive(prefix)
        self.assertIn(str(libssl), derived)
        # The file, never the directory holding it: exposing that directory is
        # exposing a package manager's prefix, and its ``etc`` and ``var`` with
        # it.
        self.assertNotIn(str(brew), derived)
        self.assertNotIn(str(brew.parent), derived)
        self.assertNotIn(str(self.root / "brew"), derived)

    def test_a_transitive_dependency_is_reached(self) -> None:
        """``libssl`` needs ``libcrypto``, and neither is written down here."""
        brew = self.root / "brew" / "lib"
        libcrypto = self.library(brew / "libcrypto.3.dylib")
        libssl = self.library(brew / "libssl.3.dylib", str(libcrypto))
        prefix = self.root / "python"
        self.library(prefix / "lib-dynload" / "_ssl.so", str(libssl))
        derived = self.derive(prefix)
        self.assertIn(str(libssl), derived)
        self.assertIn(str(libcrypto), derived)

    def test_a_link_is_resolved_and_both_spellings_are_kept(self) -> None:
        """A manager's stable ``opt`` name is a link into its versioned cellar.

        dyld opens the path the image wrote down; a bind-mount boundary names a
        literal destination in an otherwise empty root. Neither spelling is the
        other, so both are exposed -- and the file that is *validated* is the
        resolved one, because a link's own spelling is not what gets read.
        """
        cellar = self.library(self.root / "brew" / "Cellar" / "o" / "3" / "lib" / "libssl.dylib")
        stable = self.root / "brew" / "opt" / "openssl@3"
        stable.parent.mkdir(parents=True, exist_ok=True)
        stable.symlink_to(cellar.parent.parent)
        referenced = stable / "lib" / "libssl.dylib"
        prefix = self.root / "python"
        self.library(prefix / "_ssl.so", str(referenced))
        derived = self.derive(prefix)
        self.assertIn(str(cellar), derived)
        self.assertIn(str(referenced), derived)

    def test_a_dependency_already_inside_the_exposure_is_not_added(self) -> None:
        prefix = self.root / "python"
        inside = self.library(prefix / "lib" / "libpython.dylib")
        self.library(prefix / "lib-dynload" / "_x.so", str(inside))
        self.assertEqual(self.derive(prefix), ())

    def test_a_dependency_the_read_only_runtime_already_covers_is_not_added(self) -> None:
        """``/usr/lib/libSystem.B.dylib`` is in every child's view already."""
        prefix = self.root / "python"
        self.library(prefix / "_x.so", "/usr/lib/libSystem.B.dylib")
        self.assertEqual(self.derive(prefix), ())

    def test_loader_relative_names_are_not_treated_as_paths(self) -> None:
        """``@rpath`` and friends are resolved by dyld against the image itself."""
        prefix = self.root / "python"
        self.library(
            prefix / "_x.so",
            "@rpath/libfoo.dylib",
            "@loader_path/../libbar.dylib",
            "@executable_path/libbaz.dylib",
        )
        self.assertEqual(self.derive(prefix), ())

    def test_an_absent_dependency_is_skipped_rather_than_refused(self) -> None:
        """A weak link to something this host never installed.

        Skipped, not refused: if it turns out to have been required, the
        provider fails at launch as dyld naming the library it could not find,
        which is a better answer than this module refusing a build over a link
        that is never opened.
        """
        prefix = self.root / "python"
        self.library(prefix / "_x.so", str(self.root / "brew" / "lib" / "libgone.dylib"))
        self.assertEqual(self.derive(prefix), ())

    def test_a_dependency_inside_the_checkout_is_refused(self) -> None:
        """The live working tree is what the materialized copy exists to replace."""
        inside = self.library(self.repository / "vendor" / "libevil.dylib")
        prefix = self.root / "python"
        self.library(prefix / "_x.so", str(inside))
        with self.assertRaises(ContextError):
            self.derive(prefix)

    def test_a_dependency_that_is_the_home_directory_is_refused(self) -> None:
        home = self.root / "home"
        home.mkdir()
        prefix = self.root / "python"
        self.library(prefix / "_x.so", str(home))
        with mock.patch.object(Path, "home", staticmethod(lambda: home)):
            with self.assertRaises(ContextError):
                self.derive(prefix)

    def test_a_dependency_that_is_not_a_regular_file_is_refused(self) -> None:
        directory = self.root / "brew" / "lib"
        directory.mkdir(parents=True)
        prefix = self.root / "python"
        self.library(prefix / "_x.so", str(directory))
        with self.assertRaises(ContextError) as raised:
            self.derive(prefix)
        self.assertIn("not a regular file", str(raised.exception))

    def test_an_implausibly_large_dependency_is_refused(self) -> None:
        big = self.root / "brew" / "lib" / "libhuge.dylib"
        big.parent.mkdir(parents=True)
        big.write_bytes(b"")
        prefix = self.root / "python"
        self.library(prefix / "_x.so", str(big))
        with mock.patch.object(lifecycle, "_MAX_LINKED_LIBRARY_BYTES", -1):
            with self.assertRaises(ContextError) as raised:
                self.derive(prefix)
        self.assertIn("implausibly large", str(raised.exception))

    def test_a_dependency_another_account_may_rewrite_is_refused(self) -> None:
        """What the provider maps executable inside the boundary is code.

        A library some other account may write is a library somebody else
        chooses the contents of, and the sandbox would then be confining the
        provider to a runtime this host did not install.
        """
        loose = self.library(self.root / "brew" / "lib" / "libloose.dylib")
        loose.chmod(0o666)
        prefix = self.root / "python"
        self.library(prefix / "_x.so", str(loose))
        with self.assertRaises(ContextError) as raised:
            self.derive(prefix)
        self.assertIn("writable by", str(raised.exception))

    def test_a_dependency_that_is_not_a_binary_is_refused(self) -> None:
        """The name comes out of somebody else's image, so the file must answer.

        Ownership and size say who wrote a file and how big it is, not what it
        is. Without reading the container, a provider that writes its own linker
        input picks which of the operator's files this boundary exposes -- a
        shell profile, a keychain database, a notes file -- and each one passes
        every metadata check an operator-owned file passes.
        """
        secret = self.root / "documents" / "notes.txt"
        secret.parent.mkdir(parents=True)
        secret.write_text("an operator's file, owned by the operator\n")
        prefix = self.root / "python"
        self.library(prefix / "_x.so", str(secret))
        with self.assertRaises(ContextError) as raised:
            self.derive(prefix)
        self.assertIn("not a readable Mach-O image", str(raised.exception))

    def test_a_truncated_dependency_is_refused(self) -> None:
        """A magic is not a header. Nothing is admitted on four bytes."""
        stub = self.root / "brew" / "lib" / "libcut.dylib"
        stub.parent.mkdir(parents=True)
        stub.write_bytes(b"\xcf\xfa\xed\xfe" + b"\0" * 8)
        prefix = self.root / "python"
        self.library(prefix / "_x.so", str(stub))
        with self.assertRaises(ContextError) as raised:
            self.derive(prefix)
        self.assertIn("not a readable Mach-O image", str(raised.exception))

    def test_a_dependency_that_is_an_executable_is_refused(self) -> None:
        """A Mach-O, and still not something a load command may name."""
        binary = macho(self.root / "brew" / "bin" / "tool", filetype=0x2)
        prefix = self.root / "python"
        self.library(prefix / "_x.so", str(binary))
        with self.assertRaises(ContextError) as raised:
            self.derive(prefix)
        self.assertIn("not a shared library", str(raised.exception))

    def test_a_dependency_that_is_a_bundle_is_refused(self) -> None:
        """``MH_BUNDLE`` is reached through ``dlopen``, not through dyld's loader."""
        bundle = macho(self.root / "brew" / "lib" / "plugin.bundle", filetype=0x8)
        prefix = self.root / "python"
        self.library(prefix / "_x.so", str(bundle))
        with self.assertRaises(ContextError) as raised:
            self.derive(prefix)
        self.assertIn("not a shared library", str(raised.exception))

    def test_a_dylib_stub_is_admitted(self) -> None:
        """``MH_DYLIB_STUB`` is what a stripped SDK ships in a library's place."""
        stub = macho(self.root / "brew" / "lib" / "libstub.dylib", filetype=0x9)
        prefix = self.root / "python"
        self.library(prefix / "_x.so", str(stub))
        self.assertIn(str(stub), self.derive(prefix))

    def test_a_universal_dependency_is_admitted_when_every_slice_is_a_library(self) -> None:
        library = self.root / "brew" / "lib" / "libfat.dylib"
        fat_macho(
            library,
            macho(self.root / "arm-slice").read_bytes(),
            macho(self.root / "intel-slice").read_bytes(),
        )
        prefix = self.root / "python"
        self.library(prefix / "_x.so", str(library))
        self.assertIn(str(library), self.derive(prefix))

    def test_a_universal_dependency_with_a_non_library_slice_is_refused(self) -> None:
        """One readable library slice is not a licence for whatever the rest are.

        The child is the provider's interpreter, whose architecture is not
        necessarily this one, so the slice that gets loaded inside the boundary
        is not the slice a check here would have picked.
        """
        mixed = self.root / "brew" / "lib" / "libmixed.dylib"
        fat_macho(
            mixed,
            macho(self.root / "good-slice").read_bytes(),
            macho(self.root / "bad-slice", filetype=0x2).read_bytes(),
        )
        prefix = self.root / "python"
        self.library(prefix / "_x.so", str(mixed))
        with self.assertRaises(ContextError) as raised:
            self.derive(prefix)
        self.assertIn("not a shared library", str(raised.exception))

    def test_a_universal_dependency_with_an_unreadable_slice_is_refused(self) -> None:
        """A fat header may declare a slice the file does not carry."""
        broken = self.root / "brew" / "lib" / "libbroken.dylib"
        broken.parent.mkdir(parents=True)
        header = struct.pack(">2I", 0xCAFEBABE, 1)
        # An architecture record whose offset points past the end of the file.
        broken.write_bytes(header + struct.pack(">5I", 0x0100_000C, 0, 4096, 32, 0))
        prefix = self.root / "python"
        self.library(prefix / "_x.so", str(broken))
        with self.assertRaises(ContextError) as raised:
            self.derive(prefix)
        self.assertIn("not a readable Mach-O image", str(raised.exception))

    def test_more_libraries_than_the_bound_are_refused(self) -> None:
        brew = self.root / "brew" / "lib"
        names = [str(self.library(brew / f"lib{index}.dylib")) for index in range(4)]
        prefix = self.root / "python"
        self.library(prefix / "_x.so", *names)
        with mock.patch.object(lifecycle, "_MAX_LINKED_LIBRARIES", 2):
            with self.assertRaises(ContextError):
                self.derive(prefix)

    def test_linux_derives_nothing(self) -> None:
        """An ELF runtime's libraries are already under the read-only runtime.

        The derivation reads Mach-O images, of which such a host has none, and
        the previous behaviour there is the whole behaviour.
        """
        brew = self.root / "brew" / "lib"
        libssl = self.library(brew / "libssl.so")
        prefix = self.root / "python"
        self.library(prefix / "_ssl.so", str(libssl))
        with mock.patch.object(sys, "platform", "linux"):
            self.assertEqual(
                lifecycle._linked_runtime_libraries(
                    [prefix], covered=[prefix], repository=self.repository
                ),
                (),
            )

    def test_a_file_that_is_not_an_image_reads_as_no_dependencies(self) -> None:
        prefix = self.root / "python"
        prefix.mkdir()
        (prefix / "notes").write_bytes(b"not a mach-o at all")
        (prefix / "truncated.dylib").write_bytes(b"\xcf\xfa\xed\xfe")
        self.assertEqual(self.derive(prefix), ())

    def test_a_universal_archive_is_read_slice_by_slice(self) -> None:
        """python.org ships fat binaries; the union of the slices is the answer."""
        brew = self.root / "brew" / "lib"
        first = self.library(brew / "libone.dylib")
        second = self.library(brew / "libtwo.dylib")
        slices = [
            macho(self.root / "slice-one", str(first)).read_bytes(),
            macho(self.root / "slice-two", str(second)).read_bytes(),
        ]
        header = struct.pack(">2I", 0xCAFEBABE, 2)
        offset = len(header) + 40
        body = b""
        arches = b""
        for payload in slices:
            arches += struct.pack(">5I", 0x0100_000C, 0, offset + len(body), len(payload), 0)
            body += payload
        prefix = self.root / "python"
        prefix.mkdir(exist_ok=True)
        (prefix / "fat.dylib").write_bytes(header + arches + body)
        derived = self.derive(prefix)
        self.assertIn(str(first), derived)
        self.assertIn(str(second), derived)

    def test_the_provider_exposure_carries_the_derived_libraries(self) -> None:
        """The whole point: what ``subprocess_indexer`` confines the child to."""
        brew = self.root / "brew" / "lib"
        libssl = self.library(brew / "libssl.3.dylib")
        environment = self.root / "venv"
        provider = self.script(environment / "bin" / "graphify", venv=True)
        self.library(environment / "lib" / "_ssl.so", str(libssl))
        with mock.patch.object(sys, "platform", "darwin"):
            exposed = self.exposure(provider)
        self.assertIn(str(libssl), exposed)
        self.assertIn(str(environment), exposed)
        self.assertNotIn(str(brew), exposed)

    @unittest.skipUnless(sys.platform == "darwin", "Mach-O linkage is a macOS question")
    def test_the_real_ssl_extension_dependencies_are_covered(self) -> None:
        """Against this host's actual interpreter, not a fixture.

        The fixtures above prove the parse and the refusals; only this proves
        the thing the blocker was about -- that the libraries CPython's ``_ssl``
        really links against end up inside the boundary. Every absolute
        dependency that extension names must be either under the read-only
        runtime every child gets or in the derived set.

        Not every host runtime can be admitted, and this test must not assume
        it. An interpreter installed under a shared package-manager prefix whose
        ancestry is group-writable is a runtime another account may rewrite, and
        the trust rule refuses it on purpose: the derivation raises rather than
        exposing code somebody else chooses the contents of. So a refusal is
        checked here rather than swallowed -- this host is asked, independently
        of the derivation, whether one of ``_ssl``'s own dependencies really is
        untrusted, and the refusal is only accepted when it is. A refusal over a
        runtime this host does trust would be the regression this test exists to
        catch, and any other exception is not caught at all.
        """
        import _ssl  # noqa: PLC0415 - the point is this host's real extension

        extension = Path(getattr(_ssl, "__file__", "") or "")
        if not extension.is_file():  # pragma: no cover - a statically linked build
            self.skipTest("this interpreter's _ssl is not a separate extension module")
        prefix = Path(sys.base_prefix)
        system = [Path(os.path.realpath(path)) for path in lifecycle._SYSTEM_READ_PATHS]
        covered = [*system, Path(os.path.realpath(prefix))]
        # The extension's own out-of-runtime dependencies, resolved the way the
        # derivation resolves them. Computed before the derivation runs so the
        # expectation does not come from the code under test.
        external = [
            Path(os.path.realpath(name))
            for name in lifecycle._macho_dylib_names(extension)
            if name.startswith("/")
        ]
        external = [
            resolved
            for resolved in external
            if not any(lifecycle._under(resolved, root) for root in covered)
        ]
        untrusted = [str(path) for path in external if not lifecycle._trusted_library(path)]
        # The same question for the other refusal a real host can legitimately
        # hit: a dependency that resolves to something which does not declare
        # itself a shared library. Asked here so a refusal over a host whose
        # dependencies *are* all libraries still fails the test.
        malformed = [
            str(path)
            for path in external
            if (types := lifecycle._macho_filetypes(path)) is None
            or any(kind not in lifecycle._MACHO_DYLIB_FILETYPES for kind in types)
        ]
        try:
            derived = lifecycle._linked_runtime_libraries(
                [prefix], covered=[prefix], repository=self.repository
            )
        except lifecycle.ContextError as refusal:
            # The derivation walks the whole runtime, so the library it refused
            # need not be one of ``_ssl``'s: a shared package-manager prefix is
            # refused through its own ancestry, before any single dependency.
            # Either is a correct refusal; neither being true is not.
            self.assertTrue(
                untrusted
                or malformed
                or not lifecycle._trusted_library(Path(os.path.realpath(prefix))),
                "the boundary refused this host's runtime, but the runtime and "
                f"every library _ssl links to are trusted shared libraries: {refusal}",
            )
            return
        self.assertEqual(
            untrusted,
            [],
            "the boundary admitted a runtime whose libraries are writable by another account",
        )
        self.assertEqual(
            malformed,
            [],
            "the boundary admitted a dependency that is not a shared library",
        )
        for resolved in external:
            self.assertIn(
                str(resolved), derived, f"{resolved} is outside the provider's boundary"
            )


def fat_container(
    path: Path,
    *slices: bytes,
    order: str = ">",
    magic: int = 0xCAFEBABE,
    count: int | None = None,
    extents: list[tuple[int, int]] | None = None,
) -> Path:
    """A universal archive with every field of its header under the test's hand.

    :func:`fat_macho` writes a well-formed one. This writes whatever a malformed
    or hostile one would say: a count that disagrees with the records, an offset
    inside the header being read, a slice running off the end of the file, two
    slices claiming the same bytes, or the whole header in the other byte order.
    ``extents`` replaces the computed ``(offset, size)`` of each record; the
    payloads are still laid out end to end after the table, so a record can
    describe a region the file does or does not carry.
    """
    declared = len(slices) if count is None else count
    header = struct.pack(f"{order}2I", magic, declared)
    start = len(header) + 20 * len(slices)
    body = b""
    placed = []
    for payload in slices:
        placed.append((start + len(body), len(payload)))
        body += payload
    records = extents if extents is not None else placed
    arches = b""
    for offset, size in records:
        arches += struct.pack(f"{order}5I", 0x0100_000C, 0, offset, size, 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + arches + body)
    return path


class MachoContainerStructureTests(unittest.TestCase):
    """What a candidate's own container has to establish before it is exposed.

    Ownership, size and regular-file status say who wrote a file and how big it
    is. A magic and a ``filetype`` field say what four bytes and one integer
    claim -- and the name being checked came out of an ``LC_LOAD_DYLIB`` in the
    provider's own image, so those are the cheapest thing in the file for a
    provider that writes its own linker input to reproduce over arbitrary
    operator-owned bytes.

    These hold the parse to the structure behind the claim: the container is
    decoded in the byte order its magic declares, every declared region is
    checked against the length of the file that carries it, slices may not
    overlap each other or the table describing them, and each image's
    load-command region must be present and walk to exactly the size its header
    declared. A container that fails any of it is refused rather than read as
    far as it parses.
    """

    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name).resolve()

    def thin(self, *dependencies: str, filetype: int = 0x6) -> bytes:
        return macho(self.root / "payload", *dependencies, filetype=filetype).read_bytes()

    # -- containers that are read ------------------------------------------

    def test_a_thin_library_reads_as_its_filetype_and_dependencies(self) -> None:
        library = macho(self.root / "libthin.dylib", "/usr/lib/libz.dylib")
        self.assertEqual(lifecycle._macho_filetypes(library), (0x6,))
        self.assertEqual(lifecycle._macho_dylib_names(library), ("/usr/lib/libz.dylib",))

    def test_a_universal_library_reads_as_every_slice(self) -> None:
        library = fat_container(self.root / "libfat.dylib", self.thin(), self.thin(filetype=0x9))
        self.assertEqual(lifecycle._macho_filetypes(library), (0x6, 0x9))

    def test_a_swapped_universal_header_is_decoded_in_its_own_order(self) -> None:
        """``FAT_CIGAM`` is the same header written the other way round.

        Read big-endian -- which is what this did -- a count of two reads as
        33_554_432 and every slice offset is a number with no relation to the
        file, so a legitimate archive was refused as malformed and the fields
        that were supposed to bound the parse were never the fields on disk.
        """
        library = fat_container(
            self.root / "libswapped.dylib",
            self.thin(),
            self.thin(filetype=0x9),
            order="<",
        )
        # The same header value, written the other way: ``FAT_CIGAM`` on disk.
        self.assertEqual(library.read_bytes()[:4], b"\xbe\xba\xfe\xca")
        self.assertEqual(lifecycle._macho_filetypes(library), (0x6, 0x9))

    def test_a_swapped_universal_header_carries_its_dependencies(self) -> None:
        """The same decode, through the derivation that reads load commands."""
        library = fat_container(
            self.root / "libswapped.dylib",
            self.thin("/usr/lib/libz.dylib"),
            order="<",
        )
        self.assertEqual(lifecycle._macho_dylib_names(library), ("/usr/lib/libz.dylib",))

    def test_an_image_with_no_load_commands_is_read(self) -> None:
        """Zero commands and a zero-length region agree with each other."""
        library = macho(self.root / "libbare.dylib")
        self.assertEqual(lifecycle._macho_filetypes(library), (0x6,))

    # -- containers that are refused ---------------------------------------

    def refused(self, path: Path) -> None:
        self.assertIsNone(lifecycle._macho_filetypes(path))
        self.assertEqual(lifecycle._macho_dylib_names(path), ())

    def test_a_file_that_is_not_a_macho_is_refused(self) -> None:
        other = self.root / "notes.txt"
        other.write_bytes(b"not a mach-o at all")
        self.refused(other)

    def test_a_sixty_four_bit_universal_header_is_refused_as_unrecognized(self) -> None:
        """``FAT_MAGIC_64`` has wider records; guessing at them is not reading them."""
        container = self.root / "lib64fat.dylib"
        container.write_bytes(struct.pack(">2I", 0xCAFEBABF, 1) + b"\0" * 32)
        self.refused(container)

    def test_a_slice_running_past_the_end_of_the_file_is_refused(self) -> None:
        payload = self.thin()
        container = fat_container(
            self.root / "libpast.dylib", payload, extents=[(28, len(payload) + 4096)]
        )
        self.refused(container)

    def test_a_slice_beginning_past_the_end_of_the_file_is_refused(self) -> None:
        container = fat_container(
            self.root / "libgone.dylib", self.thin(), extents=[(0x10_0000, 32)]
        )
        self.refused(container)

    def test_a_slice_inside_the_architecture_table_is_refused(self) -> None:
        """A slice may not start in the header that is describing it."""
        payload = self.thin()
        container = fat_container(
            self.root / "liboverlap.dylib", payload, extents=[(4, len(payload))]
        )
        self.refused(container)

    def test_a_zero_length_slice_is_refused(self) -> None:
        container = fat_container(self.root / "libempty.dylib", self.thin(), extents=[(28, 0)])
        self.refused(container)

    def test_overlapping_slices_are_refused(self) -> None:
        """Two records claiming the same bytes make "which image is this" ambiguous."""
        payload = self.thin()
        container = fat_container(
            self.root / "libambiguous.dylib",
            payload,
            payload,
            extents=[(48, len(payload)), (48 + len(payload) // 2, len(payload))],
        )
        self.refused(container)

    def test_an_architecture_table_larger_than_the_file_is_refused(self) -> None:
        """A count is a promise about bytes the file has to carry."""
        container = fat_container(self.root / "libclaims.dylib", self.thin(), count=8)
        self.refused(container)

    def test_more_architectures_than_the_bound_are_refused(self) -> None:
        container = self.root / "libmany.dylib"
        count = lifecycle._MAX_MACHO_ARCHITECTURES + 1
        container.write_bytes(struct.pack(">2I", 0xCAFEBABE, count) + b"\0" * (20 * count))
        self.refused(container)

    def test_a_zero_architecture_universal_header_is_refused(self) -> None:
        container = self.root / "libnone.dylib"
        container.write_bytes(struct.pack(">2I", 0xCAFEBABE, 0))
        self.refused(container)

    def test_a_truncated_thin_header_is_refused(self) -> None:
        container = self.root / "libcut.dylib"
        container.write_bytes(b"\xcf\xfa\xed\xfe" + b"\0" * 8)
        self.refused(container)

    def test_a_truncated_load_command_region_is_refused(self) -> None:
        """The header declares a region; the file has to carry all of it."""
        whole = self.thin("/usr/lib/libz.dylib")
        container = self.root / "libshort.dylib"
        container.write_bytes(whole[:-8])
        self.refused(container)

    def test_a_load_command_region_declared_past_the_slice_is_refused(self) -> None:
        """A slice may not reach into the next slice's bytes to satisfy its header.

        The bytes that follow are a real, complete image, so a parse bounded by
        the file rather than by the slice would read them and admit this.
        """
        payload = self.thin()
        stretched = bytearray(payload)
        struct.pack_into("<I", stretched, 20, len(payload))  # sizeofcmds
        struct.pack_into("<I", stretched, 16, 1)  # ncmds
        container = fat_container(
            self.root / "libreach.dylib", bytes(stretched), self.thin()
        )
        self.refused(container)

    def test_a_command_count_too_large_for_its_region_is_refused(self) -> None:
        """Every command carries at least its own command and size."""
        image = bytearray(self.thin("/usr/lib/libz.dylib"))
        struct.pack_into("<I", image, 16, 64)  # ncmds, against a region of one
        container = self.root / "libcount.dylib"
        container.write_bytes(bytes(image))
        self.refused(container)

    def test_a_command_chain_that_stops_short_is_refused(self) -> None:
        """``sizeofcmds`` is the size of *all* the commands, not of a prefix.

        A chain that leaves bytes over means the region holds something other
        than the commands it was declared to hold, and reading the prefix as if
        it were the whole truth is how a trailing record goes unexamined.
        """
        image = bytearray(self.thin("/usr/lib/libz.dylib", "/usr/lib/libiconv.dylib"))
        struct.pack_into("<I", image, 16, 1)  # ncmds, against two real commands
        container = self.root / "libshortchain.dylib"
        container.write_bytes(bytes(image))
        self.refused(container)

    def test_a_command_larger_than_its_region_is_refused(self) -> None:
        image = bytearray(self.thin("/usr/lib/libz.dylib"))
        struct.pack_into("<I", image, 36, 4096)  # the first command's cmdsize
        container = self.root / "libbig.dylib"
        container.write_bytes(bytes(image))
        self.refused(container)

    def test_a_misaligned_command_size_is_refused(self) -> None:
        """dyld requires each ``cmdsize`` to be a multiple of the pointer width."""
        image = bytearray(self.thin("/usr/lib/libz.dylib"))
        declared = struct.unpack_from("<I", image, 36)[0]
        struct.pack_into("<I", image, 36, declared - 4)
        struct.pack_into("<I", image, 20, declared - 4)  # sizeofcmds, so it still walks
        container = self.root / "libodd.dylib"
        container.write_bytes(bytes(image))
        self.refused(container)

    def test_a_zero_sized_command_is_refused(self) -> None:
        """A command of no size is an unbounded walk, not a record."""
        image = bytearray(self.thin("/usr/lib/libz.dylib"))
        struct.pack_into("<I", image, 36, 0)
        container = self.root / "libzero.dylib"
        container.write_bytes(bytes(image))
        self.refused(container)

    def test_a_load_command_region_larger_than_the_bound_is_refused(self) -> None:
        image = bytearray(self.thin())
        struct.pack_into("<I", image, 20, lifecycle._MAX_MACHO_COMMAND_BYTES + 8)
        container = self.root / "libhuge.dylib"
        container.write_bytes(bytes(image))
        self.refused(container)

    def test_a_malformed_slice_refuses_the_whole_universal_archive(self) -> None:
        """One readable slice is not a licence for whatever the rest are."""
        broken = bytearray(self.thin("/usr/lib/libz.dylib"))
        struct.pack_into("<I", broken, 36, 0)
        container = fat_container(
            self.root / "libmixed.dylib", self.thin(), bytes(broken)
        )
        self.refused(container)


class ProviderIdentityTests(TemporaryWorkspace):
    """The pin is checked against the install, before the install is run.

    The manifest records the pin as the provenance of every byte in a
    generation. Until this check existed that record was a copy of what the
    operator typed: ``--indexer`` named an install, ``--pin-file`` named a
    release, and nothing compared them, so a build could publish a manifest
    naming graphifyy 0.9.58 over a graph some other release -- or some other
    distribution answering to ``extract`` -- had produced.

    Every test here runs the real check against a real ``.dist-info``. Nothing
    is stood in but the sandbox, which is a property of the host rather than of
    the install.
    """

    def setUp(self) -> None:
        super().setUp()
        self.sandbox = mock.patch.object(
            lifecycle, "containment_mechanism", lambda: lifecycle.Containment("stand-in", "/sandbox")
        )
        self.sandbox.start()
        self.addCleanup(self.sandbox.stop)

    def adapter(self, executable: Path, *, pin: lifecycle.GraphifyPin = PIN):
        return lifecycle.subprocess_indexer(str(executable), repository=self.repository, pin=pin)

    def test_the_pinned_release_installed_where_it_is_named_is_accepted(self) -> None:
        """The control. Without it every refusal below could be the fixture."""
        provider = install_provider(self.root / "venv")
        self.assertTrue(callable(self.adapter(provider)))

    def test_a_different_version_of_the_pinned_distribution_is_refused(self) -> None:
        """The manifest would otherwise name 0.9.58 over a 0.9.57 graph."""
        provider = install_provider(self.root / "venv", version="0.9.57")
        with self.assertRaises(ContextError) as raised:
            self.adapter(provider)
        self.assertIn("0.9.57", str(raised.exception))

    def test_a_different_distribution_under_the_same_script_name_is_refused(self) -> None:
        """The substitution the pin exists to make identifiable.

        ``graphify`` and ``graphifyy`` differ by one character and both may
        ship a console script called ``graphify``. Checking the file's name --
        or that *something* by that name is installed -- would accept either.
        """
        provider = install_provider(self.root / "venv", distribution="graphify")
        with self.assertRaises(ContextError) as raised:
            self.adapter(provider)
        # Both names spelled out, because one is a prefix of the other: a
        # message naming only "graphify" would read as a match.
        self.assertIn("is graphify 0.9.58, not the pinned graphifyy 0.9.58", str(raised.exception))

    def test_an_executable_installed_by_another_distribution_in_the_same_environment_is_refused(
        self,
    ) -> None:
        """The pinned release *is* installed here; the executable is not its own.

        This is the shape the finding named: the environment satisfies the pin,
        so any check that asked only "is the pinned release installed?" passes,
        while ``--indexer`` names a console script a different distribution
        wrote. Ownership is read from ``RECORD``, so the answer is about this
        file rather than about the environment around it.
        """
        environment = self.root / "venv"
        install_provider(environment)
        other = install_provider(
            environment, script="graphify-lookalike", distribution="something-else", version="1.0"
        )
        with self.assertRaises(ContextError):
            self.adapter(other)
        # The positive control, in the same environment: the pinned release's
        # own script is still accepted, so the refusal is about which
        # distribution installed the file and not about there being two.
        self.assertTrue(callable(self.adapter(environment / "bin" / "graphify")))

    def test_an_executable_no_installed_distribution_claims_is_refused(self) -> None:
        """A script dropped into a pinned environment's ``bin`` is not the pin.

        The environment is otherwise exactly right -- ``pyvenv.cfg``, the
        pinned ``.dist-info``, the lot -- and the executable named is simply
        not part of it.
        """
        environment = self.root / "venv"
        install_provider(environment)
        loose = environment / "bin" / "handmade"
        loose.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        loose.chmod(0o700)
        with self.assertRaises(ContextError):
            self.adapter(loose)

    def test_an_install_that_records_no_name_and_version_is_refused(self) -> None:
        """Unreadable identity fails closed rather than passing unchecked."""
        provider = install_provider(self.root / "venv")
        metadata = next((self.root / "venv").glob("lib/*/site-packages/*.dist-info/METADATA"))
        metadata.write_text("Metadata-Version: 2.1\n", encoding="utf-8")
        with self.assertRaises(ContextError):
            self.adapter(provider)

    def test_the_name_is_compared_the_way_an_installer_normalizes_it(self) -> None:
        """``Graphify_Y`` and ``graphify-y`` are one distribution (PEP 503).

        A pin must not fail against its own install over the spelling whoever
        packaged it happened to use.
        """
        pin = dataclasses.replace(PIN, distribution="graphify-y")
        provider = install_provider(self.root / "venv", pin=pin, distribution="Graphify_Y")
        self.assertTrue(callable(self.adapter(provider, pin=pin)))

    def test_an_executable_modified_since_it_was_installed_is_refused(self) -> None:
        """The pinned release is installed and this file is no longer it.

        An install whose console script was rewritten in place still carries
        the ``.dist-info`` of the release it was, so name and version alone
        would accept it. The installer recorded what it wrote; that is what the
        file is held to.
        """
        provider = install_provider(self.root / "venv")
        provider.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
        with self.assertRaises(ContextError) as raised:
            self.adapter(provider)
        self.assertIn("modified", str(raised.exception))

    def test_an_install_whose_record_carries_no_digest_still_verifies(self) -> None:
        """A missing hash is not a mismatch.

        ``RECORD`` is allowed to carry an empty digest -- it cannot record its
        own -- and some installers write entries that way. Refusing there would
        refuse a correctly pinned install for something that is not evidence of
        anything, so ownership and version stand on their own.
        """
        provider = install_provider(self.root / "venv", digest=False)
        self.assertTrue(callable(self.adapter(provider)))

    def test_the_check_reads_the_install_rather_than_running_the_provider(self) -> None:
        """Asking ``graphify --version`` would run the file in question.

        It would also run it outside the sandbox that exists to confine it, and
        take its own word for who it is. Nothing may be launched before the
        adapter is built.
        """
        provider = install_provider(self.root / "venv")

        def refuse_launch(argv, **kwargs):
            raise AssertionError(f"the identity check launched {argv}")

        # The check itself, not the whole adapter: building one resolves the
        # checkout root, and that is a Git call this assertion would otherwise
        # be mistaken for a provider launch.
        with mock.patch.object(subprocess, "Popen", refuse_launch):
            lifecycle._verify_provider_installation(str(provider), pin=PIN)

    def test_a_build_refuses_a_pin_the_adapter_was_not_checked_against(self) -> None:
        """One caller passes both, so a divergence is a miswiring.

        The launch reads the request's options and the manifest records the
        request's pin, so an adapter checked against one pin and driven with
        another would publish provenance nothing verified -- the same defect
        one seam over.
        """
        provider = install_provider(self.root / "venv")
        indexer = self.adapter(provider)
        request = lifecycle.IndexRequest(
            source_root=self.root / "absent",
            output_path=self.root / "absent" / "graph.bin",
            environment={},
            pin=dataclasses.replace(PIN, version="0.9.57"),
            commit="a" * 40,
            tree="b" * 40,
        )
        with self.assertRaises(ContextError):
            indexer(request)

    def test_an_unparseable_record_claims_nothing_and_the_build_is_refused(self) -> None:
        """A ``RECORD`` that cannot be read is not a ``RECORD`` that vouches.

        Nothing then owns the executable, so the refusal is the same one an
        uninstalled script gets: an unreadable install fails closed rather than
        passing unchecked.
        """
        provider = install_provider(self.root / "venv")
        dist_info = next((self.root / "venv").glob("lib/*/site-packages/*.dist-info"))

        def unparseable(stream, *arguments, **keywords):
            raise csv.Error("line contains NUL")

        with mock.patch.object(csv, "reader", unparseable):
            self.assertEqual(lifecycle._record_entries(dist_info), ())
            with self.assertRaises(ContextError):
                self.adapter(provider)

    def test_an_oversized_record_is_refused_without_being_read_whole(self) -> None:
        """``RECORD`` is a foreign file, and is bounded at the stream like one."""
        provider = install_provider(self.root / "venv")
        record = next((self.root / "venv").glob("lib/*/site-packages/*.dist-info/RECORD"))
        record.write_text("x" * (lifecycle._MAX_DIST_RECORD_BYTES + 1), encoding="utf-8")

        def refuse_whole_file_read(self: Path) -> bytes:
            raise AssertionError(f"{self} was read whole")

        with mock.patch.object(Path, "read_bytes", refuse_whole_file_read):
            with self.assertRaises(ContextError):
                self.adapter(provider)


@unittest.skipUnless(hasattr(os, "killpg"), "process groups are a POSIX facility")
class ExtractionOverrunTests(unittest.TestCase):
    """What a timed-out provider leaves running, proved against real processes.

    An assertion about which signal was sent would have passed on code that
    signalled only the direct child, which is the whole defect: an indexer that
    forks workers -- and a launcher such as ``sandbox-exec``, where the direct
    child is the launcher rather than the indexer -- outlives that signal and
    keeps writing into a scratch directory the build is about to delete.
    """

    #: Stands in for a provider that starts a worker and then overruns. The
    #: worker's pid is written where the test can read it, because the point is
    #: what happens to a process this module never had a handle on.
    PROVIDER = """
import subprocess
import sys
import time

worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
with open(sys.argv[1], "w") as handle:
    handle.write(str(worker.pid))
time.sleep(300)
"""

    #: Stands in for a provider that starts a worker and then exits on its own,
    #: leaving the worker running. The leader's exit is ordinary -- it even
    #: reports a status -- and says nothing about whether the work has stopped.
    ABANDONS_WORKER = """
import subprocess
import sys

worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
with open(sys.argv[1], "w") as handle:
    handle.write(str(worker.pid))
raise SystemExit(5)
"""

    def reaped(self, pid: int, *, within: float = 15.0) -> bool:
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                return True
            time.sleep(0.05)
        return False

    def test_a_group_that_cannot_be_established_as_empty_fails_the_run(self) -> None:
        """Sending SIGKILL is not the group being gone.

        The caller's next act is to pack or delete the state these processes
        are writing, so returning on the strength of a signal that was sent --
        rather than on a group that was observed empty -- hands the rest of the
        build a race it cannot see. A group that outlasts the kill fails the
        run instead.
        """
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(lifecycle, "_group_is_empty", lambda group: False):
                with mock.patch.object(lifecycle, "_await_group_exit", lambda group, timeout: None):
                    with self.assertRaises(ContextError) as raised:
                        lifecycle._run_contained(
                            [sys.executable, "-c", "pass"],
                            environment={"PATH": os.environ.get("PATH", "")},
                            cwd=directory,
                            timeout=30.0,
                        )
        self.assertIn("could not be stopped", str(raised.exception))

    def test_a_timed_out_run_takes_the_workers_it_started_with_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            recorded = Path(directory) / "worker.pid"
            with self.assertRaises(subprocess.TimeoutExpired):
                lifecycle._run_contained(
                    [sys.executable, "-c", self.PROVIDER, str(recorded)],
                    environment={"PATH": os.environ.get("PATH", "")},
                    cwd=directory,
                    timeout=3.0,
                )
            worker = int(recorded.read_text(encoding="utf-8"))
            self.assertNotEqual(worker, os.getpid())
            self.assertTrue(self.reaped(worker), "a worker outlived the run that started it")

    def test_a_cancelled_run_takes_the_workers_it_started_with_it(self) -> None:
        """Ctrl-C is not the timeout, and the provider never sees the signal.

        The child leads its own session, so the terminal's SIGINT reaches this
        process and not the provider. Cleaning up only on ``TimeoutExpired``
        left ``KeyboardInterrupt`` to unwind past a running provider and its
        workers, while ``build_graph`` deleted the scratch directory they were
        writing into. Every exit from the wait stops the group now, not just
        the one the timeout takes.
        """
        original = subprocess.Popen.wait
        cancelled: list[bool] = []

        def wait(child, timeout=None):
            if cancelled:
                return original(child, timeout=timeout)
            cancelled.append(True)
            # Interrupt once the provider has a worker to abandon; an interrupt
            # delivered before that would prove nothing about descendants.
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                try:
                    if recorded.read_text(encoding="utf-8").strip():
                        break
                except OSError:
                    pass
                time.sleep(0.05)
            raise KeyboardInterrupt

        with tempfile.TemporaryDirectory() as directory:
            recorded = Path(directory) / "worker.pid"
            with mock.patch.object(subprocess.Popen, "wait", wait):
                with self.assertRaises(KeyboardInterrupt):
                    lifecycle._run_contained(
                        [sys.executable, "-c", self.PROVIDER, str(recorded)],
                        environment={"PATH": os.environ.get("PATH", "")},
                        cwd=directory,
                        timeout=300.0,
                    )
            worker = int(recorded.read_text(encoding="utf-8"))
            self.assertNotEqual(worker, os.getpid())
            self.assertTrue(self.reaped(worker), "a worker outlived the run that was cancelled")

    def test_a_provider_that_exits_leaves_no_worker_behind_it(self) -> None:
        """A normal exit is not evidence that the work stopped.

        Cleaning up only on the timeout and the interrupt left the ordinary
        ending -- the leader returning a status while a worker it started is
        still running -- to be trusted. ``subprocess_indexer`` would then pack
        an artifact being concurrently modified, and ``build_graph`` would
        delete a scratch directory still being written into. The status still
        comes back; it now means what it appears to mean.
        """
        with tempfile.TemporaryDirectory() as directory:
            recorded = Path(directory) / "worker.pid"
            returncode = lifecycle._run_contained(
                [sys.executable, "-c", self.ABANDONS_WORKER, str(recorded)],
                environment={"PATH": os.environ.get("PATH", "")},
                cwd=directory,
                timeout=60.0,
            )
            self.assertEqual(returncode, 5)
            worker = int(recorded.read_text(encoding="utf-8"))
            self.assertNotEqual(worker, os.getpid())
            self.assertTrue(
                self.reaped(worker),
                "a worker outlived the provider that started it and returned",
            )

    def test_a_run_that_finishes_in_time_reports_its_own_status(self) -> None:
        # The containment is not a behaviour change for an ordinary run: the
        # exit status still comes back, and nothing is signalled.
        with tempfile.TemporaryDirectory() as directory:
            returncode = lifecycle._run_contained(
                [sys.executable, "-c", "raise SystemExit(3)"],
                environment={"PATH": os.environ.get("PATH", "")},
                cwd=directory,
                timeout=60.0,
            )
        self.assertEqual(returncode, 3)

    def test_a_run_that_leaves_nothing_behind_is_not_charged_the_grace_period(self) -> None:
        # Checking the group on every exit has to be free in the case that is
        # every real build: an empty group is a signal-0 probe, not a wait, so
        # a provider that exited with no descendants is finished the moment its
        # status is read.
        with tempfile.TemporaryDirectory() as directory:
            started = time.monotonic()
            lifecycle._run_contained(
                [sys.executable, "-c", "raise SystemExit(0)"],
                environment={"PATH": os.environ.get("PATH", "")},
                cwd=directory,
                timeout=60.0,
            )
            elapsed = time.monotonic() - started
        self.assertLess(
            elapsed,
            lifecycle._TERMINATION_GRACE_SECONDS,
            "a clean run waited out a grace period it had nothing to wait for",
        )


class BuildAndPublishTests(TemporaryWorkspace):
    def test_manifest_binds_every_required_fact(self) -> None:
        manifest = self.build()
        commit, tree = lifecycle.resolve_revision(self.repository)
        census = lifecycle.read_tracked_census(self.repository, commit)
        self.assertEqual(manifest.commit, commit)
        self.assertEqual(manifest.tree, tree)
        self.assertEqual(manifest.provider, PIN.as_metadata())
        self.assertEqual(manifest.built_at, NOW.isoformat())
        self.assertEqual(manifest.tracked_files, census.file_count)
        self.assertEqual(manifest.tracked_bytes, census.total_bytes)
        self.assertEqual(manifest.census_digest, census.digest)
        self.assertEqual(manifest.graph_digest, hashlib.sha256(b"graph-bytes").hexdigest())
        self.assertEqual(manifest.graph_bytes, len(b"graph-bytes"))
        self.assertEqual(manifest.completeness, lifecycle.COMPLETE)

    def test_manifest_round_trips_through_validation(self) -> None:
        manifest = self.build()
        self.assertEqual(lifecycle.load_manifest(manifest.to_json()), manifest)

    def test_the_unsupported_count_survives_the_build_and_the_status_report(self) -> None:
        """The number has to outlive the indexer, or it is not a report.

        ``IndexResult.notes`` are read by the build and then dropped, so a
        count that lived only there would never reach an operator. This one is
        written into the manifest, round-trips through validation, and appears
        in the summary ``status`` emits.
        """
        manifest = self.build(
            indexer=recording_indexer(indexed_files=1, unsupported_inputs=2)
        )
        self.assertEqual(manifest.unsupported_inputs, 2)
        self.assertEqual(manifest.to_json()["unsupported_inputs"], 2)
        self.assertEqual(lifecycle.load_manifest(manifest.to_json()), manifest)
        self.assertEqual(manifest.shareable_summary()["unsupported_inputs"], 2)
        status = lifecycle.graph_status(self.repository, root=self.state)
        self.assertIsNotNone(status.manifest)
        self.assertEqual(status.shareable_summary()["build"]["unsupported_inputs"], 2)

    def test_the_unsupported_count_is_not_the_unmaterialized_count(self) -> None:
        """Two different questions, so two different numbers.

        ``skipped_paths`` is what this build declined to materialize; the new
        count is what the provider could not extract from what it *was* given.
        Folding either into the other would report a number an operator cannot
        act on.
        """
        manifest = self.build(
            indexer=recording_indexer(indexed_files=1, unsupported_inputs=1)
        )
        self.assertEqual(manifest.skipped_paths, 0)
        self.assertEqual(manifest.unsupported_inputs, 1)

    def test_a_manifest_published_before_the_count_existed_still_loads(self) -> None:
        """Compatibility, bounded to exactly the one new name."""
        payload = self.build().to_json()
        payload.pop("unsupported_inputs")
        self.assertEqual(lifecycle.load_manifest(payload).unsupported_inputs, 0)
        payload["some_other_field"] = 1
        with self.assertRaises(ContextError):
            lifecycle.load_manifest(payload)

    def test_shareable_summary_carries_no_content_or_local_path(self) -> None:
        summary = self.build().shareable_summary()
        rendered = json.dumps(summary)
        self.assertNotIn(str(self.root), rendered)
        self.assertNotIn("VALUE = 1", rendered)
        self.assertNotIn("scratch", rendered)

    def test_state_is_private_to_the_operator(self) -> None:
        self.build()
        state = lifecycle.GraphStateRoot(self.repository, root=self.state)
        self.assertEqual(stat.S_IMODE(state.path.stat().st_mode), 0o700)
        generation = state.current_generation()
        self.assertEqual(stat.S_IMODE((state.generations_path / generation).stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(state.artifact_path(generation).stat().st_mode), 0o600)

    def test_refresh_publishes_a_new_immutable_generation(self) -> None:
        first = self.build(keep_previous=True)
        (self.repository / "README.md").write_text("# changed\n", encoding="utf-8")
        git(self.repository, "commit", "-q", "-am", "change")
        second = self.build(indexer=recording_indexer(b"second-graph"), keep_previous=True)
        self.assertNotEqual(first.generation, second.generation)
        self.assertNotEqual(first.commit, second.commit)
        state = lifecycle.GraphStateRoot(self.repository, root=self.state)
        self.assertEqual(state.current_generation(), second.generation)
        # The superseded generation is untouched, not rewritten in place.
        self.assertEqual(state.read_manifest(first.generation), first)
        self.assertEqual(state.artifact_path(first.generation).read_bytes(), b"graph-bytes")

    def test_pruning_keeps_only_the_published_generation(self) -> None:
        self.build()
        (self.repository / "README.md").write_text("# changed\n", encoding="utf-8")
        git(self.repository, "commit", "-q", "-am", "change")
        second = self.build()
        self.assertEqual(list(lifecycle.iter_generations(self.repository, root=self.state)), [second.generation])

    def test_pruning_happens_before_the_build_lock_is_released(self) -> None:
        """Pruning after unlocking can delete a concurrent builder's generation.

        A builder that released the lock, paused, and only then pruned would
        remove whatever a second builder published in the meantime -- or that
        builder's staging directory -- leaving ``current`` naming a directory
        that no longer exists, with both builds reporting success.
        """
        order: list[str] = []
        prune, release = lifecycle.GraphStateRoot.prune, lifecycle._BuildLock.__exit__

        def record_prune(state, *, keep):
            order.append("prune")
            return prune(state, keep=keep)

        def record_release(lock, *exception):
            order.append("unlock")
            return release(lock, *exception)

        with mock.patch.object(lifecycle.GraphStateRoot, "prune", record_prune), \
                mock.patch.object(lifecycle._BuildLock, "__exit__", record_release):
            self.build()
        self.assertEqual(order, ["prune", "unlock"])

    def test_a_failed_build_publishes_nothing(self) -> None:
        first = self.build()

        def failing(request: lifecycle.IndexRequest) -> lifecycle.IndexResult:
            raise ContextError("provider failed")

        with self.assertRaises(ContextError):
            self.build(indexer=failing)
        state = lifecycle.GraphStateRoot(self.repository, root=self.state)
        self.assertEqual(state.current_generation(), first.generation)
        self.assertEqual(list(lifecycle.iter_generations(self.repository, root=self.state)), [first.generation])

    def test_a_provider_that_writes_nothing_fails_closed(self) -> None:
        def silent(request: lifecycle.IndexRequest) -> lifecycle.IndexResult:
            return lifecycle.IndexResult()

        with self.assertRaises(ContextError):
            self.build(indexer=silent)
        self.assertEqual(list(lifecycle.iter_generations(self.repository, root=self.state)), [])

    def test_an_oversized_artifact_is_refused_before_publication(self) -> None:
        original = lifecycle.MAX_ARTIFACT_BYTES
        lifecycle.MAX_ARTIFACT_BYTES = 4
        try:
            with self.assertRaises(ContextError):
                self.build(indexer=recording_indexer(b"too-large-for-the-budget"))
        finally:
            lifecycle.MAX_ARTIFACT_BYTES = original
        self.assertEqual(list(lifecycle.iter_generations(self.repository, root=self.state)), [])

    def test_state_is_refused_inside_a_git_repository(self) -> None:
        with self.assertRaises(ContextError):
            self.build(root=self.repository / ".code-mower-state")

    def test_state_is_refused_behind_a_symlink_into_a_repository(self) -> None:
        """A lexical ancestor walk does not see the repository through a link.

        ``--state-dir /outside/link/state`` names no repository in its own
        spelling, but ``/outside/link`` can point at a directory inside one, and
        the ``O_NOFOLLOW`` opens only cover the final component of each
        directory this lane creates. Resolved, the path is inside the checkout
        and the artifacts would land in it.
        """
        inside = self.repository / "subdir"
        inside.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        os.symlink(inside, outside / "link")
        with self.assertRaises(ContextError):
            self.build(root=outside / "link" / "graph-state")
        self.assertFalse((inside / "graph-state").exists())

    def test_an_ordinary_symlinked_ancestor_is_resolved_not_refused(self) -> None:
        # Resolving, not rejecting: private roots legitimately sit behind
        # links -- macOS reaches ``/tmp`` through a link into its ``private``
        # directory -- so a symlinked ancestor outside any repository must
        # still build.
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        os.symlink(elsewhere, self.root / "linked-state")
        manifest = self.build(root=self.root / "linked-state" / "graph")
        self.assertEqual(manifest.completeness, lifecycle.COMPLETE)

    def test_an_ancestor_retargeted_after_the_check_does_not_move_the_state(self) -> None:
        """Check and use travel the same path, so retargeting between them does nothing.

        Checking a resolved snapshot and then writing through the original
        spelling is two different paths: ``/outside/link`` can resolve outside
        every repository when it is checked and point into one by the time the
        first directory is created. The state root is canonicalized once, at
        construction, and every later open goes through that canonical path, so
        a link swapped afterwards is no longer on the route.
        """
        safe = self.root / "safe"
        safe.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        link = outside / "link"
        os.symlink(safe, link)
        state = lifecycle.GraphStateRoot(self.repository, root=link / "graph-state")
        inside = self.repository / "subdir"
        inside.mkdir()
        link.unlink()
        os.symlink(inside, link)
        state.ensure()
        self.assertTrue(state.path.is_relative_to(safe))
        self.assertTrue((safe / "graph-state" / "graph").is_dir())
        self.assertFalse((inside / "graph-state").exists())

    def test_a_component_that_becomes_a_symlink_before_creation_is_refused(self) -> None:
        """The half a canonical snapshot cannot cover: a component that is not there yet.

        Resolving the root at construction settles what its *existing*
        ancestors mean. It cannot settle what a component nobody has created
        yet will mean, and a recursive ``mkdir`` would follow whatever appears
        there. Here the nested root is absent at construction and an ancestor
        of it is created as a link into the repository before ``ensure``: the
        creation must refuse rather than write state inside the repository.
        """
        outside = self.root / "outside"
        outside.mkdir()
        absent = outside / "deep" / "state"
        state = lifecycle.GraphStateRoot(self.repository, root=absent)
        inside = self.repository / "subdir"
        inside.mkdir()
        os.symlink(inside, outside / "deep")
        with self.assertRaises(ContextError):
            state.ensure()
        self.assertFalse((inside / "state").exists())

    def test_a_precreated_root_behind_a_new_ancestor_symlink_is_refused(self) -> None:
        """The bypass a deepest-existing-prefix walk leaves open.

        Finding the deepest component that exists and opening *that* with
        ``O_NOFOLLOW`` refuses an ancestor link only while the final directory
        is still absent -- because then the walk has to create it, one
        component at a time. Pre-create the final directory behind the link and
        the walk has nothing left to create: it opens the whole absolute base
        in one call, ``O_NOFOLLOW`` clears the leaf it was pointed at, and every
        ancestor above the leaf is resolved exactly as the planted link
        intended. The previous test leaves that directory absent and so never
        reaches this.

        Here the root is absent at construction, ``<repo>/subdir/state`` is
        pre-created, and the missing ancestor becomes a link to
        ``<repo>/subdir``. The walk has to refuse on the ancestor itself.
        """
        outside = self.root / "outside"
        outside.mkdir()
        absent = outside / "deep" / "state"
        state = lifecycle.GraphStateRoot(self.repository, root=absent)
        inside = self.repository / "subdir"
        (inside / "state").mkdir(parents=True)
        os.symlink(inside, outside / "deep")
        # The leaf really is a directory and really is not a link, so nothing
        # about the final component can catch this.
        self.assertTrue(absent.is_dir())
        with self.assertRaises(ContextError):
            state.ensure()
        self.assertFalse((inside / "state" / "graph").exists())
        self.assertEqual(list((inside / "state").iterdir()), [])

    def test_an_ancestor_swapped_before_an_operation_refuses_it(self) -> None:
        """A swapped ancestor is refused on the walk, not written through.

        Every mutation opens its directory by walking from ``/`` with
        ``O_NOFOLLOW`` on each component, so an ancestor that has become a
        symlink is refused where it is met rather than resolved into whatever
        it points at.
        """
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        home = self.root / "home"
        home.mkdir()
        state = lifecycle.GraphStateRoot(self.repository, root=home / "st")
        state.ensure()
        decoy = self.root / "decoy"
        os.rename(home, decoy)
        os.symlink(elsewhere, home)
        # Shaped like real state, so the refusal has to come from the walk
        # rather than from the tree being absent through the link.
        (elsewhere / "st" / "graph" / state.workspace / "generations").mkdir(
            mode=0o700, parents=True
        )
        with self.assertRaises(ContextError):
            state.prune(keep=None)
        with self.assertRaises(ContextError):
            state.remove_all()
        self.assertTrue((elsewhere / "st" / "graph" / state.workspace).is_dir())

    def test_a_swap_after_the_walk_cannot_redirect_a_removal(self) -> None:
        """The half a recheck cannot cover: a swap at the operation boundary.

        Revalidating the base immediately before ``shutil.rmtree(self.path)``
        reads as safe and is not. The recheck resolves the spelling once and
        the removal resolves it again, so an ancestor swapped between those two
        resolutions sends the whole recursive delete somewhere the check never
        saw -- and the window is real however small, because the attacker picks
        the instant.

        Here the swap is made deterministic at exactly that boundary: the
        moment the walk has returned its descriptor and the deletion is about
        to begin, ``holder`` is renamed aside and replaced with a link to a
        private victim tree of the same shape. A path-based removal deletes the
        victim. A descriptor-relative one deletes what the descriptor really
        names, because there is no second resolution left to hijack.
        """
        holder = self.root / "holder"
        holder.mkdir()
        state = lifecycle.GraphStateRoot(self.repository, root=holder / "state")
        state.ensure()
        victim = self.root / "victim"
        target = victim / "state" / "graph" / state.workspace / "generations"
        target.mkdir(mode=0o700, parents=True)
        secret = target / "secret"
        secret.write_bytes(b"not this process's to delete")
        decoy = self.root / "decoy"
        original = state._open_owned

        def swap_then_hand_over(*, depth: int):
            handle = original(depth=depth)
            os.rename(holder, decoy)
            os.symlink(victim, holder)
            return handle

        state._open_owned = swap_then_hand_over
        self.assertTrue(state.remove_all())
        self.assertTrue(secret.exists())
        self.assertTrue((victim / "state" / "graph" / state.workspace).is_dir())
        self.assertFalse((decoy / "state" / "graph" / state.workspace).exists())

    def test_a_symlink_inside_the_tree_is_unlinked_rather_than_followed(self) -> None:
        """A removal walks its own tree without leaving it.

        A link planted among the generations names a path outside the state
        root; deleting through it would delete the target. It is removed as the
        link it is.
        """
        outside = self.root / "outside"
        outside.mkdir()
        keepsake = outside / "keepsake"
        keepsake.write_bytes(b"outside the state root")
        state = lifecycle.GraphStateRoot(self.repository, root=self.root / "st")
        state.ensure()
        planted = state.generations_path / "planted"
        os.symlink(outside, planted)
        self.assertTrue(state.remove_all())
        self.assertFalse(state.path.exists())
        self.assertTrue(keepsake.exists())

    def test_a_manifest_no_reader_could_load_publishes_nothing(self) -> None:
        """Publication validates the whole manifest before it touches state.

        A manifest that this process can write but ``load_manifest`` refuses
        would otherwise become ``current``, prune the generation that worked,
        and read back ``invalid`` on the next status -- a build reporting
        success while destroying the only usable graph.
        """
        first = self.build()
        state = lifecycle.GraphStateRoot(self.repository, root=self.state)
        unreadable = dataclasses.replace(
            first,
            generation=uuid.uuid4().hex,
            skipped_paths=lifecycle.MAX_SKIPPED_PATHS + 1,
        )
        with self.assertRaises(ContextError):
            state.publish(unreadable, b"graph-bytes")
        self.assertEqual(state.current_generation(), first.generation)
        self.assertEqual(list(lifecycle.iter_generations(self.repository, root=self.state)), [first.generation])
        self.assertEqual(state.read_manifest(first.generation), first)


class StatusFailsClosedTests(TemporaryWorkspace):
    def test_a_fresh_build_is_current(self) -> None:
        manifest = self.build()
        status = lifecycle.graph_status(self.repository, root=self.state)
        self.assertEqual(status.state, "current")
        self.assertTrue(status.usable)
        self.assertEqual(status.manifest, manifest)

    def test_no_state_is_absent_and_unusable(self) -> None:
        status = lifecycle.graph_status(self.repository, root=self.state)
        self.assertEqual(status.state, "absent")
        self.assertFalse(status.usable)

    def test_a_new_commit_makes_the_graph_stale(self) -> None:
        self.build()
        (self.repository / "README.md").write_text("# changed\n", encoding="utf-8")
        git(self.repository, "commit", "-q", "-am", "change")
        status = lifecycle.graph_status(self.repository, root=self.state)
        self.assertEqual(status.state, "stale")
        self.assertFalse(status.usable)

    def test_a_generation_pruned_mid_read_is_read_again(self) -> None:
        # Readers take no lock, so a refresh can publish and prune between the
        # pointer read and the validation of what it named. The failure that
        # produces is about a directory a healthy build superseded, not about
        # the graph the operator has.
        first = self.build()
        second = self.build(indexer=recording_indexer(b"second-graph"))
        raced = lifecycle.GenerationStatus(
            state="invalid",
            generation=first.generation,
            detail="local graph generation is missing its manifest",
        )
        real, attempts = lifecycle._status_once, []

        def once(state, repository, **keywords):
            attempts.append(1)
            return raced if len(attempts) == 1 else real(state, repository, **keywords)

        with mock.patch.object(lifecycle, "_status_once", once):
            status = lifecycle.graph_status(self.repository, root=self.state)
        self.assertEqual(len(attempts), 2)
        self.assertTrue(status.usable)
        self.assertEqual(status.generation, second.generation)

    def test_a_verdict_about_the_published_generation_is_not_retried(self) -> None:
        # The retry exists for a moved pointer only. A genuinely corrupt
        # current generation is reported on the first read, not polled.
        manifest = self.build()
        artifact = lifecycle.GraphStateRoot(self.repository, root=self.state).artifact_path(manifest.generation)
        artifact.write_bytes(b"tampered!!!")
        real, attempts = lifecycle._status_once, []

        def once(state, repository, **keywords):
            attempts.append(1)
            return real(state, repository, **keywords)

        with mock.patch.object(lifecycle, "_status_once", once):
            status = lifecycle.graph_status(self.repository, root=self.state)
        self.assertEqual(status.state, "corrupt")
        self.assertEqual(len(attempts), 1)

    def test_a_tampered_artifact_is_corrupt(self) -> None:
        manifest = self.build()
        artifact = lifecycle.GraphStateRoot(self.repository, root=self.state).artifact_path(manifest.generation)
        artifact.write_bytes(b"tampered!!!")  # same length, different content
        status = lifecycle.graph_status(self.repository, root=self.state)
        self.assertEqual(status.state, "corrupt")
        self.assertFalse(status.usable)

    def test_a_truncated_artifact_is_corrupt(self) -> None:
        manifest = self.build()
        artifact = lifecycle.GraphStateRoot(self.repository, root=self.state).artifact_path(manifest.generation)
        artifact.write_bytes(b"short")
        self.assertEqual(lifecycle.graph_status(self.repository, root=self.state).state, "corrupt")

    def test_an_oversized_artifact_is_refused_on_read(self) -> None:
        manifest = self.build()
        state = lifecycle.GraphStateRoot(self.repository, root=self.state)
        artifact = state.artifact_path(manifest.generation)
        original = lifecycle.MAX_ARTIFACT_BYTES
        lifecycle.MAX_ARTIFACT_BYTES = 4
        try:
            self.assertIn(
                lifecycle.graph_status(self.repository, root=self.state).state,
                ("corrupt", "oversized", "invalid"),
            )
        finally:
            lifecycle.MAX_ARTIFACT_BYTES = original
        self.assertTrue(artifact.exists())

    def test_a_partial_build_is_unusable_by_default(self) -> None:
        self.build(indexer=recording_indexer(completeness=lifecycle.PARTIAL))
        self.assertEqual(lifecycle.graph_status(self.repository, root=self.state).state, "partial")
        allowed = lifecycle.graph_status(self.repository, root=self.state, require_complete=False)
        self.assertEqual(allowed.state, "current")

    def test_a_corrupt_manifest_is_invalid(self) -> None:
        manifest = self.build()
        path = (
            lifecycle.GraphStateRoot(self.repository, root=self.state).generations_path
            / manifest.generation
            / lifecycle.MANIFEST_NAME
        )
        path.write_text("{not json", encoding="utf-8")
        self.assertEqual(lifecycle.graph_status(self.repository, root=self.state).state, "invalid")

    def test_a_manifest_missing_its_revision_binding_is_invalid(self) -> None:
        manifest = self.build()
        payload = manifest.to_json()
        payload.pop("tree")
        path = (
            lifecycle.GraphStateRoot(self.repository, root=self.state).generations_path
            / manifest.generation
            / lifecycle.MANIFEST_NAME
        )
        path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertEqual(lifecycle.graph_status(self.repository, root=self.state).state, "invalid")

    def test_a_manifest_relabelled_to_another_generation_is_invalid(self) -> None:
        manifest = self.build()
        payload = manifest.to_json()
        payload["generation"] = "f" * 32
        path = (
            lifecycle.GraphStateRoot(self.repository, root=self.state).generations_path
            / manifest.generation
            / lifecycle.MANIFEST_NAME
        )
        path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertEqual(lifecycle.graph_status(self.repository, root=self.state).state, "invalid")

    def test_a_corrupt_pointer_is_invalid(self) -> None:
        self.build()
        (lifecycle.GraphStateRoot(self.repository, root=self.state).path / lifecycle.CURRENT_NAME).write_text(
            "../../elsewhere\n", encoding="utf-8"
        )
        self.assertEqual(lifecycle.graph_status(self.repository, root=self.state).state, "invalid")

    def test_group_readable_state_is_invalid(self) -> None:
        """State loosened after the fact fails closed rather than being used."""
        self.build()
        path = lifecycle.GraphStateRoot(self.repository, root=self.state).path
        path.chmod(0o750)
        try:
            self.assertEqual(lifecycle.graph_status(self.repository, root=self.state).state, "invalid")
        finally:
            path.chmod(0o700)

    def test_a_group_readable_artifact_is_invalid(self) -> None:
        manifest = self.build()
        artifact = lifecycle.GraphStateRoot(self.repository, root=self.state).artifact_path(manifest.generation)
        artifact.chmod(0o640)
        try:
            self.assertEqual(lifecycle.graph_status(self.repository, root=self.state).state, "invalid")
        finally:
            artifact.chmod(0o600)


class GitBoundaryTests(TemporaryWorkspace):
    """The other half of the offline boundary: Git's own reads.

    The provider runs inside a sandbox, but the census reader and the blob
    materializer are Git children of this process, outside it. In a partial
    clone their reads can fetch missing objects from a remote, so the boundary
    has to cover them too.
    """

    def commit(self) -> str:
        return lifecycle.resolve_revision(self.repository)[0]

    def test_git_children_get_no_lazy_fetch_and_no_transport(self) -> None:
        environment = lifecycle.git_environment()
        self.assertEqual(environment["GIT_NO_LAZY_FETCH"], "1")
        # Set but empty: git reads the variable as the complete list of
        # permitted transports, and an empty list permits none.
        self.assertEqual(environment["GIT_ALLOW_PROTOCOL"], "")
        self.assertEqual(environment["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(environment["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(environment["GIT_CONFIG_SYSTEM"], os.devnull)

    def test_git_children_ignore_replacement_objects(self) -> None:
        self.assertEqual(lifecycle.git_environment()["GIT_NO_REPLACE_OBJECTS"], "1")

    def test_a_replacement_object_cannot_substitute_committed_content(self) -> None:
        """``refs/replace`` changes what a read returns, not what a commit names.

        Every ordinary Git read honours a replacement, so a census and a
        materialization would bind bytes the recorded commit and tree do not
        contain -- and deleting the replacement afterwards would leave
        ``graph_status`` still reporting ``current``, because it compares object
        names and nothing else. The unguarded read is asserted first so this
        cannot pass by the replacement quietly not applying.
        """
        tracked = "example_pkg/config.py"
        committed = (self.repository / tracked).read_text(encoding="utf-8")
        blob = git(self.repository, "rev-parse", f"HEAD:{tracked}").strip()
        decoy = self.root / "decoy.py"
        decoy.write_text("VALUE = 'substituted'\n", encoding="utf-8")
        substitute = git(self.repository, "hash-object", "-w", str(decoy)).strip()
        git(self.repository, "replace", blob, substitute)
        self.assertEqual(git(self.repository, "cat-file", "blob", blob), decoy.read_text(encoding="utf-8"))

        census = lifecycle.read_tracked_census(self.repository, self.commit())
        entry = next(item for item in census.entries if item.path == tracked)
        # ``ls-tree --long`` reports the replacement's size while still naming
        # the original blob, so the census is bound too, not only the content.
        self.assertEqual(entry.size, len(committed.encode("utf-8")))
        destination = self.root / "materialized"
        lifecycle.materialize_tracked_files(self.repository, census, destination)
        self.assertEqual((destination / tracked).read_text(encoding="utf-8"), committed)

    def test_git_children_inherit_no_ambient_secret(self) -> None:
        with mock.patch.dict(os.environ, {"AWS_SECRET_ACCESS_KEY": "not-a-real-secret"}):
            self.assertNotIn("AWS_SECRET_ACCESS_KEY", lifecycle.git_environment())

    def test_the_transport_denial_outranks_repository_local_configuration(self) -> None:
        # Local configuration belongs to the untrusted checkout and is always
        # read, so the denial has to travel on the command line, which is the
        # only level above it.
        self.assertIn("protocol.allow=never", lifecycle._GIT_SAFETY_OPTIONS)

    def test_a_full_clone_is_read_without_complaint(self) -> None:
        lifecycle.refuse_lazy_object_fetch(self.repository)
        self.assertTrue(lifecycle.read_tracked_census(self.repository, self.commit()).entries)

    def test_a_partial_clone_is_refused_before_its_tree_is_read(self) -> None:
        census = lifecycle.read_tracked_census(self.repository, self.commit())
        git(self.repository, "config", "--local", "remote.origin.promisor", "true")
        with self.assertRaises(ContextError):
            lifecycle.read_tracked_census(self.repository, self.commit())
        with self.assertRaises(ContextError):
            lifecycle.materialize_tracked_files(self.repository, census, self.root / "fresh")
        self.assertFalse((self.root / "fresh").exists())

    def test_a_partial_clone_build_publishes_nothing(self) -> None:
        git(self.repository, "config", "--local", "remote.origin.partialclonefilter", "blob:none")
        with self.assertRaises(ContextError):
            self.build()
        self.assertEqual(lifecycle.graph_status(self.repository, root=self.state).state, "absent")

    def test_the_partial_clone_extension_is_refused_too(self) -> None:
        # The other shape it takes: a repository-format extension, with the
        # version bump that makes git accept one.
        git(self.repository, "config", "--local", "core.repositoryformatversion", "1")
        git(self.repository, "config", "--local", "extensions.partialclone", "origin")
        with self.assertRaises(ContextError):
            lifecycle.refuse_lazy_object_fetch(self.repository)


class CheckoutIdentityTests(TemporaryWorkspace):
    """One checkout is one workspace, however the command was spelled."""

    def workspace(self, path: Path) -> str:
        return lifecycle.GraphStateRoot(path, root=self.state).workspace

    def test_a_subdirectory_resolves_to_the_checkout_root(self) -> None:
        subdirectory = self.repository / "example_pkg"
        self.assertEqual(lifecycle.checkout_root(subdirectory), self.repository)
        self.assertEqual(self.workspace(subdirectory), self.workspace(self.repository))

    def test_a_symlinked_spelling_of_one_checkout_is_one_workspace(self) -> None:
        link = self.root / "link-to-checkout"
        link.symlink_to(self.repository)
        self.assertEqual(self.workspace(link), self.workspace(self.repository))

    def test_a_graph_built_at_the_root_is_current_from_a_subdirectory(self) -> None:
        # The census is whole-tree, so a subdirectory asks about exactly the
        # generation the root published. Reporting ``absent`` there would send
        # a consumer to rebuild a graph it already has.
        self.build()
        status = lifecycle.graph_status(self.repository / "example_pkg", root=self.state)
        self.assertEqual(status.state, "current")
        self.assertTrue(status.usable)

    def test_a_build_from_a_subdirectory_publishes_the_checkouts_generation(self) -> None:
        published = lifecycle.build_graph(
            self.repository / "example_pkg", pin=PIN, indexer=recording_indexer(),
            root=self.state, now=NOW,
        )
        self.assertEqual(
            list(lifecycle.iter_generations(self.repository, root=self.state)),
            [published.generation],
        )
        # The whole tree, not the subdirectory's slice of it: the census is
        # read from the commit with ``--full-tree``, so where the command ran
        # cannot narrow what the graph was built over.
        self.assertEqual(
            published.census_digest,
            lifecycle.read_tracked_census(self.repository, published.commit).digest,
        )
        root_status = lifecycle.graph_status(self.repository, root=self.state)
        self.assertEqual((root_status.state, root_status.generation), ("current", published.generation))

    def test_remove_from_a_subdirectory_deletes_the_checkouts_graph(self) -> None:
        # The defect this covers reported success while deleting nothing: an
        # operator clearing a graph from ``src/`` was told it was gone.
        self.build()
        self.assertTrue(lifecycle.remove_graph(self.repository / "example_pkg", root=self.state))
        self.assertEqual(lifecycle.graph_status(self.repository, root=self.state).state, "absent")

    def test_doctor_from_a_subdirectory_sees_the_checkouts_generation(self) -> None:
        self.build()
        with stand_in_containment(("/sandbox",)):
            report = lifecycle.doctor_report(
                self.repository / "example_pkg", pin=PIN, root=self.state
            )
        self.assertEqual(report["status"], "pass")

    def test_linked_worktrees_of_one_repository_keep_separate_state(self) -> None:
        # Normalizing to a worktree root must not collapse two worktrees into
        # one workspace: each holds its own revision, so a generation built for
        # one is not a graph of the other's content.
        other = self.root / "side"
        git(self.repository, "worktree", "add", "-q", "-b", "side", str(other))
        other = other.resolve()
        self.assertEqual(lifecycle.checkout_root(other), other)
        self.assertNotEqual(self.workspace(other), self.workspace(self.repository))
        self.build()
        self.assertEqual(lifecycle.graph_status(other, root=self.state).state, "absent")
        # ...and a subdirectory of the linked worktree resolves to that
        # worktree, not to the repository it was created from.
        self.assertEqual(lifecycle.checkout_root(other / "example_pkg"), other)

    def test_two_unrelated_checkouts_keep_separate_state(self) -> None:
        other = self.root / "other"
        other.mkdir()
        self.assertNotEqual(self.workspace(other), self.workspace(self.repository))

    def test_a_path_outside_any_repository_keeps_its_resolved_path(self) -> None:
        # Identity stays defined for a path Git cannot place. The verbs that
        # need Git fail on their own terms; naming state must not be the step
        # that breaks, or ``remove`` could not clean up after one.
        outside = self.root / "not-a-repository"
        outside.mkdir()
        self.assertEqual(lifecycle.checkout_root(outside), outside)
        self.assertEqual(
            lifecycle.checkout_root(self.root / "absent"), (self.root / "absent").resolve()
        )


class RemoveTests(TemporaryWorkspace):
    def test_remove_takes_the_build_lock(self) -> None:
        # A removal running beside a build deletes its sources, its output and
        # its generations; the builder then either fails or recreates state
        # that ``remove`` has already reported as gone.
        self.build()
        taken: list[str] = []
        lock = lifecycle.GraphStateRoot.lock

        def record_lock(state):
            taken.append("lock")
            return lock(state)

        with mock.patch.object(lifecycle.GraphStateRoot, "lock", record_lock):
            self.assertTrue(lifecycle.remove_graph(self.repository, root=self.state))
        self.assertEqual(taken, ["lock"])

    def test_the_lock_survives_the_removal_it_serializes(self) -> None:
        # The inode a waiting builder is blocked on must still be there when
        # the remover lets go of it. A lock file inside the deleted tree would
        # be unlinked mid-removal and the next builder would lock a new one.
        self.build()
        state = lifecycle.GraphStateRoot(self.repository, root=self.state)
        self.assertFalse(state.lock_path.is_relative_to(state.path))
        before = state.lock_path.stat().st_ino
        self.assertTrue(lifecycle.remove_graph(self.repository, root=self.state))
        self.assertTrue(state.lock_path.exists())
        self.assertEqual(state.lock_path.stat().st_ino, before)

    def test_the_retained_lock_carries_nothing_and_stays_private(self) -> None:
        self.build()
        state = lifecycle.GraphStateRoot(self.repository, root=self.state)
        lifecycle.remove_graph(self.repository, root=self.state)
        self.assertEqual(state.lock_path.read_bytes(), b"")
        self.assertEqual(stat.S_IMODE(state.lock_path.stat().st_mode), 0o600)

    def test_removing_nothing_creates_nothing(self) -> None:
        # A removal on an installation that never opted in must not bring a
        # private state tree into existence just to report that it is empty.
        state = lifecycle.GraphStateRoot(self.repository, root=self.state)
        self.assertFalse(lifecycle.remove_graph(self.repository, root=self.state))
        self.assertFalse(state.path.exists())
        self.assertFalse(state.lock_path.exists())

    def test_remove_deletes_every_generation(self) -> None:
        self.build()
        state = lifecycle.GraphStateRoot(self.repository, root=self.state)
        self.assertTrue(lifecycle.remove_graph(self.repository, root=self.state))
        self.assertFalse(state.path.exists())
        self.assertEqual(lifecycle.graph_status(self.repository, root=self.state).state, "absent")

    def test_remove_is_idempotent(self) -> None:
        self.assertFalse(lifecycle.remove_graph(self.repository, root=self.state))

    def test_remove_refuses_state_that_is_not_private(self) -> None:
        self.build()
        path = lifecycle.GraphStateRoot(self.repository, root=self.state).path
        path.chmod(0o755)
        try:
            with self.assertRaises(ContextError):
                lifecycle.remove_graph(self.repository, root=self.state)
            self.assertTrue(path.exists())
        finally:
            path.chmod(0o700)


class DoctorTests(TemporaryWorkspace):
    def test_an_unconfigured_installation_skips_rather_than_fails(self) -> None:
        report = lifecycle.doctor_report(self.repository, pin=None, root=self.state)
        self.assertEqual(report["status"], "skip")
        self.assertEqual({check["status"] for check in report["checks"]}, {"skip"})

    def test_a_healthy_build_passes(self) -> None:
        self.build()
        # Isolation is a property of the host, not of this build; a host that
        # offers a sandbox is the healthy case being described here.
        with stand_in_containment(("/sandbox",)):
            report = lifecycle.doctor_report(self.repository, pin=PIN, root=self.state)
        self.assertEqual(report["status"], "pass")

    def test_a_host_that_cannot_contain_a_provider_fails_doctor(self) -> None:
        self.build()
        with no_containment():
            report = lifecycle.doctor_report(self.repository, pin=PIN, root=self.state)
        self.assertEqual(report["status"], "fail")
        isolation = [check for check in report["checks"] if check["check"] == "context-graph-isolation"]
        self.assertEqual([check["status"] for check in isolation], ["fail"])

    def test_isolation_is_not_asked_about_when_nothing_is_pinned(self) -> None:
        report = lifecycle.doctor_report(self.repository, pin=None, root=self.state)
        isolation = [check for check in report["checks"] if check["check"] == "context-graph-isolation"]
        self.assertEqual([check["status"] for check in isolation], ["skip"])

    def test_a_stale_graph_fails_doctor(self) -> None:
        self.build()
        (self.repository / "README.md").write_text("# changed\n", encoding="utf-8")
        git(self.repository, "commit", "-q", "-am", "change")
        report = lifecycle.doctor_report(self.repository, pin=PIN, root=self.state)
        self.assertEqual(report["status"], "fail")

    def test_doctor_output_carries_no_indexed_content(self) -> None:
        self.build()
        rendered = json.dumps(lifecycle.doctor_report(self.repository, pin=PIN, root=self.state))
        self.assertNotIn("VALUE = 1", rendered)
        self.assertNotIn("not-a-real-secret", rendered)


class CommandTests(TemporaryWorkspace):
    def pin_file(self) -> Path:
        path = self.root / "pin.json"
        path.write_text(json.dumps(PIN.as_metadata()), encoding="utf-8")
        return path

    def indexer_script(self, *, complete: bool = True, **installed) -> Path:
        """A stand-in for a pinned provider CLI, so no package is required.

        It answers to ``extract`` and writes its state into the directory it
        was run in, which is the contract ``docs/graphify-evaluation.md``
        records for the evaluated release.

        Installed the way a pinned release really is -- a console script in a
        virtual environment beside the ``.dist-info`` its installer wrote --
        because that is what both the containment boundary and the pin check
        read before a build runs anything. A loose script in a temporary
        directory is refused, and these end-to-end tests should run against the
        arrangement an operator is actually told to pin into rather than one
        the rules would reject.
        """
        return install_provider(
            self.root / ("provider-venv" if complete else "provider-venv-partial"),
            script="fake-indexer",
            body=(
                "#!/bin/sh\n"
                '[ "$1" = "extract" ] || exit 64\n'
                # The pinned CLI requires a scan target here and exits 1 without
                # one, so the stand-in refuses the same argv the real provider
                # refuses rather than accepting a launch that could never work.
                '[ -n "$2" ] || exit 65\n'
                'case "$2" in -*) exit 65 ;; esac\n'
                '[ -d "$2" ] || exit 65\n'
                # The real output root, with the two documents the pinned
                # ``--no-cluster`` branch writes there.
                "mkdir -p graphify-out\n"
                'printf \'{"nodes": [], "edges": []}\' > graphify-out/graph.json\n'
                # A complete run stamps every input it was shown; a partial one
                # leaves the manifest empty, which is what an unprocessed code
                # file looks like to the collector.
                + (
                    (
                        # The real pin stamps ``_md5_file`` of the bytes it was
                        # handed, and the collector checks the row against the
                        # immutable materialized copy. A constant here would be
                        # a stand-in that never reads its inputs, so it stamps
                        # the actual digest -- ``md5 -q`` on macOS, ``md5sum``
                        # elsewhere -- and a build/refresh round trip exercises
                        # the same contract a real provider has to meet.
                        # Three spellings because the host decides which exists:
                        # openssl and md5 ship with macOS, md5sum with GNU
                        # coreutils. An empty result is left empty rather than
                        # faked, so a host with none of them fails the coverage
                        # check loudly instead of passing on a constant.
                        "digest_of() {\n"
                        "  h=$(openssl dgst -md5 -r \"$1\" 2>/dev/null | cut -d' ' -f1)\n"
                        "  [ -n \"$h\" ] || h=$(md5 -q \"$1\" 2>/dev/null)\n"
                        "  [ -n \"$h\" ] || h=$(md5sum \"$1\" 2>/dev/null | cut -d' ' -f1)\n"
                        "  printf '%s' \"$h\"\n"
                        "}\n"
                        "{ printf '{'; sep=''; "
                        "find . -path ./graphify-out -prune -o -type f -print | "
                        "sed 's|^\\./||' | while read -r f; do "
                        'h=$(digest_of "$f"); '
                        'printf \'%s"%s":{"mtime":1,"seen":2,'
                        '"ast_hash":"%s",'
                        "\"semantic_hash\":\"%s\"}' \"$sep\" \"$f\" \"$h\" \"$h\"; "
                        "sep=','; done; printf '}'; } > graphify-out/manifest.json\n"
                    )
                    if complete
                    else "printf '{}' > graphify-out/manifest.json\n"
                )
            ),
            **installed,
        )

    def run_command(self, *arguments: str) -> tuple[int, str]:
        from contextlib import redirect_stdout
        from io import StringIO

        buffer = StringIO()
        with redirect_stdout(buffer):
            code = command.main(list(arguments))
        return code, buffer.getvalue()

    def base(self) -> list[str]:
        return ["--repo-path", str(self.repository), "--state-dir", str(self.state), "--json"]

    def test_build_status_refresh_remove_round_trip(self) -> None:
        # The only test that launches a provider for real, so it is also the
        # only one that needs the host to offer the sandbox a build requires.
        require_containment(self)
        pin, indexer = str(self.pin_file()), str(self.indexer_script())
        code, output = self.run_command("build", *self.base(), "--pin-file", pin, "--indexer", indexer)
        self.assertEqual(code, 0, output)
        published = json.loads(output)
        self.assertEqual(published["status"], "published")

        code, output = self.run_command("status", *self.base())
        self.assertEqual(code, 0, output)
        self.assertTrue(json.loads(output)["usable"])

        # A second ``build`` refuses; ``refresh`` is the explicit rebuild verb.
        code, _ = self.run_command("build", *self.base(), "--pin-file", pin, "--indexer", indexer)
        self.assertEqual(code, 1)
        code, output = self.run_command("refresh", *self.base(), "--pin-file", pin, "--indexer", indexer)
        self.assertEqual(code, 0, output)
        self.assertNotEqual(json.loads(output)["generation"], published["generation"])

        code, output = self.run_command("remove", *self.base())
        self.assertEqual(code, 0, output)
        self.assertTrue(json.loads(output)["removed"])
        code, output = self.run_command("status", *self.base())
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output)["state"], "absent")

    def test_the_verbs_address_one_checkout_from_any_directory_inside_it(self) -> None:
        """``--repo-path`` defaults to the current directory, so this is the
        common case rather than an exotic one: the graph is built once at the
        root and then asked about from wherever the operator is working.

        Built through the injected indexer rather than the launcher, because
        what is under test is which state the verbs address, not containment.
        The artifact is a real (empty) provider graph document: ``status``
        exits zero only when the query reader can consume the generation too.
        """
        document = b'{"nodes": [], "edges": []}'
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
            info = tarfile.TarInfo("graph.json")
            info.size = len(document)
            archive.addfile(info, io.BytesIO(document))
        self.build(indexer=recording_indexer(buffer.getvalue()))
        inside = ["--repo-path", str(self.repository / "example_pkg"),
                  "--state-dir", str(self.state), "--json"]
        code, output = self.run_command("status", *inside)
        self.assertEqual(code, 0, output)
        self.assertTrue(json.loads(output)["usable"])
        code, output = self.run_command("doctor", *inside)
        self.assertEqual(code, 0, output)
        generation = [check for check in json.loads(output)["checks"]
                      if check["check"] == "context-graph-generation"]
        self.assertEqual([check["status"] for check in generation], ["pass"])
        code, output = self.run_command("remove", *inside)
        self.assertEqual(code, 0, output)
        self.assertTrue(json.loads(output)["removed"])
        # Removed the checkout's graph, not a namesake of its own: the root
        # now reports absent too.
        code, output = self.run_command("status", *self.base())
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output)["state"], "absent")

    def test_a_provider_that_admits_an_incomplete_run_is_not_usable(self) -> None:
        # End to end through the real launcher: the provider exits zero and
        # writes state, and the build is still refused because its own report
        # denies completion. Exit status is not completion evidence.
        require_containment(self)
        code, output = self.run_command(
            "build", *self.base(),
            "--pin-file", str(self.pin_file()),
            "--indexer", str(self.indexer_script(complete=False)),
        )
        # The build says so itself. Reporting ``current`` here and ``partial``
        # one command later would describe an unusable generation as usable for
        # exactly as long as it took to ask again.
        self.assertEqual(code, 1, output)
        published = json.loads(output)
        self.assertFalse(published["usable"])
        self.assertEqual(published["completeness"], lifecycle.PARTIAL)
        code, output = self.run_command("status", *self.base())
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output)["state"], "partial")

    def test_an_incomplete_build_is_printed_as_partial(self) -> None:
        require_containment(self)
        arguments = [argument for argument in self.base() if argument != "--json"]
        code, output = self.run_command(
            "build", *arguments,
            "--pin-file", str(self.pin_file()),
            "--indexer", str(self.indexer_script(complete=False)),
        )
        self.assertEqual(code, 1, output)
        self.assertIn("Local graph: partial", output)
        self.assertNotIn("Local graph: current", output)

    def test_status_reports_stale_with_a_nonzero_exit(self) -> None:
        self.build()
        (self.repository / "README.md").write_text("# changed\n", encoding="utf-8")
        git(self.repository, "commit", "-q", "-am", "change")
        code, output = self.run_command("status", *self.base())
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output)["state"], "stale")

    def test_build_without_a_pin_is_refused(self) -> None:
        code, _ = self.run_command("build", *self.base(), "--indexer", str(self.indexer_script()))
        self.assertEqual(code, 1)
        self.assertEqual(list(lifecycle.iter_generations(self.repository, root=self.state)), [])

    def test_remove_hides_the_private_path_unless_asked(self) -> None:
        self.build()
        _, output = self.run_command("remove", *self.base())
        self.assertNotIn(str(self.state), output)

    def test_doctor_reports_an_unconfigured_installation(self) -> None:
        code, output = self.run_command("doctor", *self.base())
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(output)["status"], "skip")

    def test_command_is_registered_on_the_cli(self) -> None:
        from code_mower import cli, integration_plugins

        self.assertTrue(callable(cli.COMMAND_HANDLERS["context-graph"]))
        self.assertIs(integration_plugins.load_integration_handler("context-graph"), command.main)
        self.assertIn("context-graph", cli.COMMAND_DESCRIPTIONS)


if __name__ == "__main__":  # pragma: no cover - direct invocation
    unittest.main()
