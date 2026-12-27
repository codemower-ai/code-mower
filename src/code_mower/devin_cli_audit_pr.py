#!/usr/bin/env python3
"""Devin CLI audit - informational local reviewer lane for Code Mower.

This wrapper runs the installed Devin CLI as a non-interactive, bounded,
read-only reviewer against a separately checked-out PR head. It validates the
exact head, parses a normalized verdict JSON, and posts an authoritative
trailer-bearing PR comment plus an audit verdict artifact. A target-bound lineage
refusal emits only UNKNOWN/needs metadata and does not perform a review.

Exit codes:
    0  PASS, BLOCKED, or stale-head requeue comment posted (or dry-run printed)
    1  configuration, network, or Devin CLI runtime failure
    2  UNKNOWN verdict emitted (caller should investigate)

Trailer protocol:
    <!-- DEVIN_CLI_AUDIT_STATE: devin-cli-audit-done -->
    <!-- DEVIN_CLI_AUDIT_STATE: devin-cli-audit-blocked -->
    <!-- DEVIN_CLI_AUDIT_STATE: needs-devin-cli-audit -->
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

if __package__ in {None, ""}:
    module_dir = Path(__file__).resolve().parent
    sys.path.insert(0, str(module_dir.parent))
    from code_mower.provider_runners.process import prepare_ephemeral_audit_home
    from code_mower.builder_lineage import ContractError
    from code_mower import audit_limits as code_mower_audit_limits
    from code_mower import prompts as code_mower_prompts
    from code_mower.provider_runners import (
        audit_exit_code,
        bind_actions_run_comment_id,
        build_allowlisted_child_env,
        clip_text,
        fetch_base_ref_sha,
        fetch_branch_head_sha,
    fetch_pr_head_sha_unless_local_matches,
    fetch_pull_request,
        format_audit_comment_header,
        limit_comment_body,
        local_head_sha,
        one_line,
        parse_repo_paths,
        post_pr_comment,
        ProviderWorkspaceError,
        require_exact_keys,
        resolve_github_token_from_stdin_or_env,
        run_git,
        validate_repo_path_for_wrapper,
        verify_checkout_at_head,
    working_tree_status,
        write_audit_verdict_artifact,
    )
elif __package__ == "tools":  # pragma: no cover - direct helper execution
    from provider_runners.process import prepare_ephemeral_audit_home  # type: ignore
    from builder_lineage import ContractError  # type: ignore
    import audit_limits as code_mower_audit_limits  # type: ignore
    import prompts as code_mower_prompts  # type: ignore
    from provider_runners import (  # type: ignore
        audit_exit_code,
        bind_actions_run_comment_id,
        build_allowlisted_child_env,
        clip_text,
        fetch_base_ref_sha,
        fetch_branch_head_sha,
    fetch_pr_head_sha_unless_local_matches,
    fetch_pull_request,
        format_audit_comment_header,
        limit_comment_body,
        local_head_sha,
        one_line,
        parse_repo_paths,
        post_pr_comment,
        ProviderWorkspaceError,
        require_exact_keys,
        resolve_github_token_from_stdin_or_env,
        run_git,
        validate_repo_path_for_wrapper,
        verify_checkout_at_head,
    working_tree_status,
        write_audit_verdict_artifact,
    )
else:  # pragma: no cover - exercised after package extraction
    from .provider_runners.process import prepare_ephemeral_audit_home
    from .builder_lineage import ContractError
    from . import audit_limits as code_mower_audit_limits
    from . import prompts as code_mower_prompts
    from .provider_runners import (
        audit_exit_code,
        bind_actions_run_comment_id,
        build_allowlisted_child_env,
        clip_text,
        fetch_base_ref_sha,
        fetch_branch_head_sha,
    fetch_pr_head_sha_unless_local_matches,
    fetch_pull_request,
        format_audit_comment_header,
        limit_comment_body,
        local_head_sha,
        one_line,
        parse_repo_paths,
        post_pr_comment,
        ProviderWorkspaceError,
        require_exact_keys,
        resolve_github_token_from_stdin_or_env,
        run_git,
        validate_repo_path_for_wrapper,
        verify_checkout_at_head,
    working_tree_status,
        write_audit_verdict_artifact,
    )


DEFAULT_DEVIN_COMMAND = "devin"
DEFAULT_TIMEOUT_SECONDS = 900
DEFAULT_BASE_REF = "origin/main"
DEFAULT_MAX_DIFF_BYTES = code_mower_audit_limits.DEFAULT_MAX_DIFF_BYTES
DEFAULT_MAX_DIFF_HARD_LIMIT_BYTES = (
    code_mower_audit_limits.DEFAULT_MAX_DIFF_HARD_LIMIT_BYTES
)
DEFAULT_PROMPT_LENSES = code_mower_prompts.DEFAULT_REVIEW_LENSES
MAX_RENDERED_FINDINGS = 50
MAX_SUMMARY_CHARS = 4_000
MAX_FINDING_TITLE_CHARS = 300
MAX_FINDING_FILE_CHARS = 500
MAX_FINDING_DETAIL_CHARS = 4_000
TRAILER_PREFIX = "DEVIN_CLI_AUDIT_STATE"
PASS_TRAILER = f"<!-- {TRAILER_PREFIX}: devin-cli-audit-done -->"
BLOCKED_TRAILER = f"<!-- {TRAILER_PREFIX}: devin-cli-audit-blocked -->"
NEEDS_TRAILER = f"<!-- {TRAILER_PREFIX}: needs-devin-cli-audit -->"
_MAX_GIT_STDERR_BYTES = 64 * 1024
# Independent, explicit byte bounds for the Devin CLI process. Overflow on
# either stream fails closed; raw bytes never leave this module.
MAX_DEVIN_STDOUT_BYTES = 4 * 1024 * 1024
MAX_DEVIN_STDERR_BYTES = 1 * 1024 * 1024
# Explicit bound for the NUL-delimited changed-file name list. Overflow fails
# closed: a partial list would silently narrow the set of paths a blocker
# finding is allowed to name.
MAX_CHANGED_FILE_NAMES_BYTES = 1 * 1024 * 1024
_DISPOSABLE_CLONE_TIMEOUT_SECONDS = 300
_READ_CHUNK_BYTES = 64 * 1024
_GROUP_TERM_GRACE_SECONDS = 0.2
_REAP_TIMEOUT_SECONDS = 10
VERDICT_JSON_KEYS = {"verdict", "summary", "findings"}
FINDING_KEYS = {"severity", "title", "file", "line", "detail"}
BLOCKER_SEVERITIES = {"P0", "P1", "P2"}
SCHEMA_PLACEHOLDER_TEXT = frozenset({"test", "example", "placeholder", "t", "d"})
FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


class StaleHeadError(RuntimeError):
    """Raised when the PR head moves during the audit."""


class AuthorExcludedError(RuntimeError):
    """Raised when the PR author is the same as the reviewer lane."""


class LineageRefusalError(ContractError):
    """A refusal after trusted policy/target acquisition, never review evidence."""

    def __init__(self, target, base_sha: str, observed_base, checkout: Path):
        super().__init__(
            "Review not performed. Owner action: select an eligible noncontributor "
            "reviewer lane or reconcile the PR identity and complete trusted lineage history."
        )
        self.target = target
        self.base_sha = base_sha
        self.observed_base = observed_base
        self.checkout = checkout


class MalformedOutputError(RuntimeError):
    """Raised when the Devin CLI output cannot be parsed or is not trustworthy."""


class NoTrustworthyVerdictError(RuntimeError):
    """Raised when no trustworthy PASS/BLOCKED verdict can be produced."""


def _placeholder_equal(value: object) -> bool:
    return str(value or "").strip().strip("`'\"").lower() in SCHEMA_PLACEHOLDER_TEXT


def _normalize_diff_path(value: object) -> str:
    path = str(value or "").strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    if path.startswith(("a/", "b/")):
        path = path[2:]
    return path


def _diff_file_matches(file_path: str, allowed_files: set[str]) -> bool:
    if file_path in allowed_files:
        return True
    suffix_matches = [
        path
        for path in allowed_files
        if path.endswith(f"/{file_path}") or file_path.endswith(f"/{path}")
    ]
    return len(suffix_matches) == 1


def _resolve_diff_hard_limit(max_diff_bytes: int, max_diff_hard_limit_bytes: int) -> int:
    if max_diff_bytes <= 0:
        raise ValueError("max_diff_bytes must be greater than zero")
    hard_limit = max_diff_hard_limit_bytes
    if hard_limit <= 0:
        raise ValueError("max_diff_hard_limit_bytes must be greater than zero")
    if hard_limit < max_diff_bytes:
        raise ValueError(
            "max_diff_hard_limit_bytes must be greater than or equal to max_diff_bytes"
        )
    return hard_limit


@dataclass
class BoundedProcessResult:
    """Metadata-only result of a bounded, deadline-aware subprocess run.

    ``stdout``/``stderr`` hold at most the configured number of bytes. Callers
    that must not leak provider output simply never read them.
    """

    stdout: bytes = b""
    stderr: bytes = b""
    stdout_bytes: int = 0
    stderr_bytes: int = 0
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    timed_out: bool = False
    returncode: Optional[int] = None


def _signal_process_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except OSError:
        # Already gone, or not ours to signal; either way there is nothing to
        # clean up and the failure must not mask the audit outcome.
        pass


def _terminate_process_group(process: "subprocess.Popen[bytes]") -> None:
    """Terminate and reap the child plus everything in its process group.

    Every bounded child is started with ``start_new_session=True``, so the
    child is its own group leader and any process it spawned inherits that
    group. Signalling the group is what keeps a timed-out or overflowing
    provider from leaving grandchildren behind.
    """

    if process.returncode is not None:
        # Already reaped; the pid may have been recycled, so signalling it now
        # could hit an unrelated process group.
        return
    pgid: Optional[int] = None
    if hasattr(os, "getpgid") and hasattr(os, "killpg"):
        try:
            pgid = os.getpgid(process.pid)
        except OSError:
            pgid = None
    if pgid is not None and pgid == process.pid:
        _signal_process_group(pgid, signal.SIGTERM)
        # Deliberately sleep rather than wait() here: reaping the child frees
        # its pid, and that pid is the group id we are about to signal again.
        time.sleep(_GROUP_TERM_GRACE_SECONDS)
        # Always follow with SIGKILL: the direct child exiting on SIGTERM says
        # nothing about children it spawned.
        _signal_process_group(pgid, signal.SIGKILL)
    else:  # pragma: no cover - only reachable if the session split failed
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait(timeout=_REAP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:  # pragma: no cover - kill should suffice
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=_REAP_TIMEOUT_SECONDS)
        except Exception:
            pass


def _stream_bounded_process(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Optional[Dict[str, str]] = None,
    timeout: float,
    max_stdout_bytes: int,
    max_stderr_bytes: int,
    stop_on_stdout_overflow: bool = True,
    stop_on_stderr_overflow: bool = True,
) -> BoundedProcessResult:
    """Run ``argv`` with independent byte bounds and a hard wall-clock deadline.

    Both pipes are drained through a deadline-aware selector loop, so a stalled
    or chatty child can neither block the lane nor buffer unbounded output. On
    timeout or overflow the whole spawned process group is terminated and the
    direct child reaped before returning.
    """

    if timeout <= 0:
        raise ValueError("timeout must be greater than zero")
    if max_stdout_bytes <= 0:
        raise ValueError("max_stdout_bytes must be greater than zero")
    if max_stderr_bytes <= 0:
        raise ValueError("max_stderr_bytes must be greater than zero")

    process = subprocess.Popen(
        list(argv),
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    assert process.stdout is not None and process.stderr is not None
    buffers: Dict[str, List[bytes]] = {"stdout": [], "stderr": []}
    counts: Dict[str, int] = {"stdout": 0, "stderr": 0}
    limits: Dict[str, int] = {
        "stdout": max_stdout_bytes,
        "stderr": max_stderr_bytes,
    }
    stops: Dict[str, bool] = {
        "stdout": stop_on_stdout_overflow,
        "stderr": stop_on_stderr_overflow,
    }
    truncated: Dict[str, bool] = {"stdout": False, "stderr": False}
    timed_out = False
    stop = False
    deadline = time.monotonic() + timeout
    selector = selectors.DefaultSelector()
    try:
        selector.register(process.stdout, selectors.EVENT_READ, "stdout")
        selector.register(process.stderr, selectors.EVENT_READ, "stderr")
        while selector.get_map() and not stop:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            events = selector.select(timeout=remaining)
            if not events:
                timed_out = True
                break
            for key, _mask in events:
                stream = str(key.data)
                try:
                    chunk = os.read(key.fileobj.fileno(), _READ_CHUNK_BYTES)
                except OSError:
                    selector.unregister(key.fileobj)
                    continue
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                previous_bytes = counts[stream]
                counts[stream] = previous_bytes + len(chunk)
                if counts[stream] <= limits[stream]:
                    buffers[stream].append(chunk)
                    continue
                keep = max(0, limits[stream] - previous_bytes)
                if keep:
                    buffers[stream].append(chunk[:keep])
                truncated[stream] = True
                if stops[stream]:
                    stop = True
        if timed_out or stop:
            _terminate_process_group(process)
        else:
            try:
                process.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                timed_out = True
                _terminate_process_group(process)
    except BaseException:
        _terminate_process_group(process)
        raise
    finally:
        selector.close()
        for pipe in (process.stdout, process.stderr):
            try:
                pipe.close()
            except Exception:
                pass

    return BoundedProcessResult(
        stdout=b"".join(buffers["stdout"]),
        stderr=b"".join(buffers["stderr"]),
        stdout_bytes=counts["stdout"],
        stderr_bytes=counts["stderr"],
        stdout_truncated=truncated["stdout"],
        stderr_truncated=truncated["stderr"],
        timed_out=timed_out,
        returncode=process.returncode,
    )


def _run_git_limited(
    cwd: Path,
    args: Sequence[str],
    *,
    max_bytes: int,
    timeout: int = 120,
) -> tuple[str, int, bool]:
    """Run a git command while bounding captured stdout bytes and wall time.

    Both pipes are drained through a deadline-aware selector loop so a stalled
    git process or filter cannot block the lane indefinitely, and stdout is
    never buffered beyond ``max_bytes``. On timeout or overflow the whole git
    process group -- including any filter/textconv child it spawned -- is
    terminated and reaped.
    """

    if max_bytes <= 0:
        raise ValueError("max_bytes must be greater than zero")
    if timeout <= 0:
        raise ValueError("timeout must be greater than zero")
    result = _stream_bounded_process(
        ["git", *args],
        cwd=cwd,
        timeout=timeout,
        max_stdout_bytes=max_bytes,
        # Git stderr is diagnostic plumbing only; dropping the overflow keeps a
        # chatty-but-healthy git from aborting an otherwise complete diff.
        max_stderr_bytes=_MAX_GIT_STDERR_BYTES,
        stop_on_stdout_overflow=True,
        stop_on_stderr_overflow=False,
    )

    if result.timed_out:
        # Metadata-only failure reason: no raw process output may reach
        # exceptions, comments, or artifacts.
        raise NoTrustworthyVerdictError(
            f"git diff collection exceeded the {timeout}s deadline; "
            "no trustworthy verdict available"
        )

    if not result.stdout_truncated and result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode or 1,
            ["git", *args],
            output=result.stdout,
            stderr=result.stderr,
        )
    text = result.stdout.decode("utf-8", errors="ignore")
    if result.stdout_truncated:
        text = (
            text.rstrip()
            + "\n\n[diff truncated by devin-cli-audit wrapper; hard limit reached]\n"
        )
    return text, result.stdout_bytes, result.stdout_truncated


def _resolve_base_ref(
    repo_path: Path,
    base_ref: str,
    *,
    expected_base_sha: str | None = None,
    expected_base_ref: str | None = None,
    revalidate_base_sha: Callable[[], str | None] | None = None,
) -> str:
    """Resolve the current base SHA, fetching when a remote is configured."""

    try:
        return fetch_base_ref_sha(
            repo_path,
            base_ref,
            expected_base_sha=expected_base_sha,
            expected_base_ref=expected_base_ref,
            revalidate_base_sha=revalidate_base_sha,
        )
    except (subprocess.CalledProcessError, OSError):
        # If no remote is configured, fall back to a purely local ref so the
        # wrapper still works in checked-out test fixtures and offline repos.
        remotes = run_git(repo_path, ["remote"], check=False, timeout=30).stdout.strip()
        if not remotes:
            return run_git(
                repo_path,
                ["rev-parse", "--verify", f"{base_ref}^{{commit}}"],
                timeout=30,
            ).stdout.strip()
        raise


def _resolve_diff(
    repo_path: Path,
    pr_number: int,
    base_ref: str,
    expected_head_sha: str,
    max_diff_bytes: int,
    max_diff_hard_limit_bytes: int,
    *, fetched_base_ref: str | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Build a bounded diff and changed-files list from exact base/head SHAs."""

    hard_limit = _resolve_diff_hard_limit(max_diff_bytes, max_diff_hard_limit_bytes)

    fetched_head_ref = fetch_pr_head_sha_unless_local_matches(
        repo_path,
        pr_number,
        expected_head_sha=expected_head_sha,
    )
    if fetched_head_ref.lower() != expected_head_sha.lower():
        raise StaleHeadError(
            f"local checkout head changed before diff: {expected_head_sha} -> {fetched_head_ref}"
        )

    fetched_base_ref = fetched_base_ref or _resolve_base_ref(repo_path, base_ref)
    diff_range = f"{fetched_base_ref}...{fetched_head_ref}"

    # The changed-file list goes through the same bounded primitive as the diff
    # itself and fails closed on overflow: a silently truncated list would
    # narrow the set of paths a blocker finding is allowed to name. ``-z`` keeps
    # the names NUL-delimited, so paths containing newlines, quotes, or
    # non-ASCII bytes survive parsing without git's path quoting.
    max_name_bytes = MAX_CHANGED_FILE_NAMES_BYTES
    names_text, names_bytes, names_truncated = _run_git_limited(
        repo_path,
        ["diff", "--name-only", "-z", "--no-ext-diff", "--find-renames", diff_range],
        max_bytes=max_name_bytes,
        timeout=120,
    )
    if names_truncated:
        raise NoTrustworthyVerdictError(
            f"PR changed-file list exceeds the {max_name_bytes} byte limit; "
            f"measured at least {names_bytes} bytes; "
            "no trustworthy verdict available"
        )
    changed_files = tuple(name for name in names_text.split("\0") if name)

    diff, full_diff_bytes, was_truncated = _run_git_limited(
        repo_path,
        ["diff", "--no-ext-diff", "--find-renames", "--unified=80", diff_range],
        max_bytes=hard_limit,
        timeout=120,
    )
    if was_truncated:
        raise NoTrustworthyVerdictError(
            f"PR diff exceeds the configured hard limit ({hard_limit} bytes); "
            f"measured at least {full_diff_bytes} bytes. "
            "Increase audit.max_diff_hard_limit_bytes and requeue."
        )

    return diff, changed_files


def _resolve_command() -> str:
    return os.environ.get("CODE_MOWER_DEVIN_CLI_COMMAND", DEFAULT_DEVIN_COMMAND).strip() or DEFAULT_DEVIN_COMMAND


def _resolve_model() -> str:
    for name in (
        "CODE_MOWER_DEVIN_CLI_MODEL",
        "DEVIN_CLI_MODEL",
        "DEVIN_MODEL",
    ):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def _is_excluded_author(author: str) -> bool:
    authors_env = os.environ.get("DEVIN_CLI_BOT_AUTHORS", "")
    if authors_env:
        default_authors = tuple(a.strip().lower() for a in authors_env.split(",") if a.strip())
    else:
        default_authors = (
            "devin-cli-audit-bot",
            "devin-cli-audit-bot[bot]",
            "devin-ai-integration",
            "devin-ai-integration[bot]",
        )
    return author.strip().lower() in default_authors


@dataclass
class DevinCliVerdict:
    verdict: str  # PASS, BLOCKED, or UNKNOWN
    prose: str
    summary: str = ""
    findings: Tuple[Dict[str, Any], ...] = field(default_factory=tuple)
    p0_count: int = 0
    p1_count: int = 0
    p2_count: int = 0
    p3_count: int = 0
    mismatch_note: str = ""

    @property
    def blocker_count(self) -> int:
        return self.p0_count + self.p1_count + self.p2_count


def _unknown_verdict(reason: str) -> DevinCliVerdict:
    return DevinCliVerdict(
        verdict="UNKNOWN",
        prose=f"Devin CLI Audit Result — INCOMPLETE\n\n{one_line(reason, MAX_SUMMARY_CHARS)}",
        summary=reason,
    )


def build_prompt(
    *,
    repo: str,
    pr_number: int,
    pr_meta: Dict[str, Any],
    head_sha: str,
    diff: str,
    prompt_lenses: Tuple[str, ...],
    prompt_dir: Optional[Path] = None,
    max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES,
    max_diff_hard_limit_bytes: int = DEFAULT_MAX_DIFF_HARD_LIMIT_BYTES,
    display_name: str = "Devin CLI",
) -> tuple[str, Dict[str, Any]]:
    review_prompt = code_mower_prompts.load_review_prompt(
        prompt_lenses,
        prompt_dir=prompt_dir,
    )
    # The diff was already bounded at the hard limit by _resolve_diff. Include
    # the complete diff whenever it fits within the hard limit, even when it
    # exceeds the normal target, so a partial review can never become a
    # trustworthy PASS. Fail closed only when the hard limit is exceeded.
    full_bytes = len(diff.encode("utf-8", errors="replace"))
    if full_bytes > max_diff_hard_limit_bytes:
        raise NoTrustworthyVerdictError(
            "PR diff exceeds the configured hard limit "
            f"({max_diff_hard_limit_bytes} bytes); measured {full_bytes} bytes. "
            "Increase audit.max_diff_hard_limit_bytes and requeue."
        )
    clipped_diff = diff
    truncated = False
    included_bytes = full_bytes
    adaptive_expanded = full_bytes > max_diff_bytes
    body = str(pr_meta.get("body") or "").strip() or "(empty)"
    title = str(pr_meta.get("title") or "").strip() or "(untitled)"

    prompt = f"""You are the {display_name} informational reviewer inside Code Mower.

This is an informational, non-merge-authority audit. Do not claim merge
authority, do not ask the operator to run tests, and do not use any source-edit
tools. Review the PR for bugs, security issues, and correctness problems that
CI is unlikely to catch.

Workspace agent configuration (for example `.devin/`, `.claude/`, `.github/`, `AGENTS.md`,
and `.mcp.json`) is deliberately absent from your checkout; review changes to
those files from the diff below.

# Code Mower Review Doctrine

{review_prompt.strip()}

# Required Response

Return exactly one JSON object with this shape and no markdown, no code fences,
and no commentary outside the JSON object:

{{
  "verdict": "pass" | "blocked",
  "summary": "short summary",
  "findings": [
    {{
      "severity": "P0" | "P1" | "P2" | "P3",
      "title": "short finding title",
      "file": "path/from/repo",
      "line": 1,
      "detail": "specific reason this matters"
    }}
  ]
}}

Use verdict "blocked" if any P0, P1, or P2 finding is present. Use "pass" only
when there are no P0/P1/P2 findings. Keep PASS terse and do not pad it with
low-signal notes. Use P3 for non-blocking observations only.

# Pull Request

Repository: {repo}
PR: #{pr_number}
Head SHA: {head_sha}
Title: {title}

Body:
{body}

# Diff

```diff
{clipped_diff}
```
"""
    diagnostics = {
        "full_diff_bytes": full_bytes,
        "included_diff_bytes": included_bytes,
        "max_diff_bytes": max_diff_bytes,
        "max_diff_hard_limit_bytes": max_diff_hard_limit_bytes,
        "diff_truncated": truncated,
        "adaptive_expanded": adaptive_expanded,
        "prompt_lenses": list(prompt_lenses),
        "prompt_bytes": len(prompt.encode("utf-8")),
    }
    return prompt, diagnostics


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    text = text.strip()
    if not text:
        return None
    # Try the whole output first.
    try:
        loaded = json.loads(text)
        if isinstance(loaded, dict):
            return loaded
    except json.JSONDecodeError:
        pass
    # Try a fenced JSON block.
    match = FENCE_RE.search(text)
    if match:
        try:
            loaded = json.loads(match.group(1).strip())
            if isinstance(loaded, dict):
                return loaded
        except json.JSONDecodeError:
            pass
    # Fall back to the first '{' and last '}'.
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            loaded = json.loads(text[start : end + 1])
            if isinstance(loaded, dict):
                return loaded
        except json.JSONDecodeError:
            pass
    return None


def _validate_devin_cli_verdict(
    data: Dict[str, Any] | None,
    changed_files: set[str],
) -> DevinCliVerdict:
    if not isinstance(data, dict):
        return _unknown_verdict("Devin CLI output did not contain a parseable JSON object")

    key_error = require_exact_keys(data, VERDICT_JSON_KEYS, "top-level object")
    if key_error:
        return _unknown_verdict(f"structured verdict is unusable: {key_error}")

    declared = str(data.get("verdict") or "").strip().lower()
    if declared not in ("pass", "blocked"):
        return _unknown_verdict(f"verdict is {declared!r}, expected 'pass' or 'blocked'")

    summary = str(data.get("summary") or "").strip()
    if not summary or _placeholder_equal(summary):
        return _unknown_verdict("structured verdict summary is empty or placeholder")

    raw_findings = data.get("findings", [])
    if not isinstance(raw_findings, list):
        return _unknown_verdict("findings must be an array")

    p_counts: Dict[int, int] = {0: 0, 1: 0, 2: 0, 3: 0}
    all_findings: List[Dict[str, Any]] = []
    rendered: List[Dict[str, Any]] = []

    for idx, raw in enumerate(raw_findings):
        where = f"findings[{idx}]"
        if not isinstance(raw, dict):
            return _unknown_verdict(f"{where} is not an object")
        key_error = require_exact_keys(raw, FINDING_KEYS, where)
        if key_error:
            return _unknown_verdict(f"structured verdict is unusable: {key_error}")

        severity = str(raw.get("severity") or "").strip().upper()
        if severity not in {"P0", "P1", "P2", "P3"}:
            return _unknown_verdict(
                f"{where}.severity is {severity!r}, expected P0/P1/P2/P3"
            )

        for field_name in ("title", "file", "detail"):
            field_value = str(raw.get(field_name) or "").strip()
            if not field_value or _placeholder_equal(field_value):
                return _unknown_verdict(
                    f"{where}.{field_name} is empty or placeholder"
                )

        file_path = _normalize_diff_path(raw.get("file"))
        if severity in BLOCKER_SEVERITIES and (
            not file_path or not _diff_file_matches(file_path, changed_files)
        ):
            return _unknown_verdict(
                f"{where}.file {file_path!r} is not present in the PR diff"
            )

        try:
            line = int(raw.get("line"))
        except (TypeError, ValueError):
            line = 0

        p_counts[int(severity[1])] += 1
        normalized_finding = {
            "severity": severity,
            "title": one_line(str(raw.get("title")), MAX_FINDING_TITLE_CHARS),
            "file": one_line(file_path, MAX_FINDING_FILE_CHARS),
            "line": line,
            "detail": clip_text(str(raw.get("detail")), MAX_FINDING_DETAIL_CHARS),
        }
        all_findings.append(normalized_finding)
        if len(rendered) < MAX_RENDERED_FINDINGS:
            rendered.append(normalized_finding)

    blocker_count = p_counts[0] + p_counts[1] + p_counts[2]
    if blocker_count > 0:
        verdict = "BLOCKED"
        mismatch_note = (
            "structured verdict declared pass but blocker findings are present"
            if declared == "pass"
            else ""
        )
    elif declared == "pass":
        verdict = "PASS"
        mismatch_note = ""
    else:
        return _unknown_verdict(
            "structured verdict declared blocked but no P0/P1/P2 findings were present"
        )

    prose = _render_structured_prose(summary, rendered, len(raw_findings))

    return DevinCliVerdict(
        verdict=verdict,
        prose=prose,
        summary=summary,
        findings=tuple(all_findings),
        p0_count=p_counts[0],
        p1_count=p_counts[1],
        p2_count=p_counts[2],
        p3_count=p_counts[3],
        mismatch_note=mismatch_note,
    )


def _render_structured_prose(
    summary: str,
    findings: List[Dict[str, Any]],
    total_findings: int,
) -> str:
    lines = ["Devin CLI Audit Result — BLOCKED", "", "Summary:", "", clip_text(summary, MAX_SUMMARY_CHARS), ""]
    if not findings:
        lines.append("Findings: none.")
    else:
        lines.extend(["Findings:", ""])
        for finding in findings:
            lines.append(
                f"- [{finding['severity']}] {finding['title']} -- "
                f"`{finding['file']}:{finding['line']}`"
            )
            for detail_line in finding["detail"].splitlines():
                lines.append(f"  {detail_line}")
    omitted = total_findings - len(findings)
    if omitted > 0:
        lines.extend([
            "",
            f"... {omitted} additional finding(s) omitted from the comment "
            "to stay within GitHub's comment limits.",
        ])
    return "\n".join(lines)


def _render_pass_prose(summary: str) -> str:
    return (
        "Devin CLI Audit Result — PASS\n\n"
        "Summary:\n\n"
        f"{clip_text(summary, MAX_SUMMARY_CHARS)}"
    )


def _render_unknown_prose(reason: str) -> str:
    return (
        "Devin CLI Audit Result — INCOMPLETE\n\n"
        "Summary:\n\n"
        f"{one_line(reason, MAX_SUMMARY_CHARS)}"
    )


_MAX_GITIGNORE_TOTAL_BYTES = 1024 * 1024
_WorktreeEntry = Tuple[Any, ...]
_GIT_META_ROOT_ENTRIES = ("HEAD", "index", "packed-refs", "refs", "reftable")
_GIT_META_NESTED_FILES = (("info", "grafts"), ("objects", "info", "alternates"))


def _open_nofollow(path: str, flags: int, *, dir_fd: Optional[int] = None) -> int:
    open_flags = flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if dir_fd is None:
        return os.open(path, open_flags)
    return os.open(path, open_flags, dir_fd=dir_fd)


def _hash_fd_bounded(
    file_fd: int,
    expected_size: Optional[int],
    *,
    collect_limit: Optional[int] = None,
) -> Tuple[Optional[str], Optional[bytes]]:
    hasher = hashlib.sha256()
    chunks: Optional[list[bytes]] = [] if collect_limit is not None else None
    total = 0
    while True:
        chunk = os.read(file_fd, _READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if expected_size is not None and total > expected_size:
            return None, None
        hasher.update(chunk)
        if chunks is not None:
            if collect_limit is not None and total > collect_limit:
                raise NoTrustworthyVerdictError(
                    "disposable Devin CLI checkout .gitignore files exceed size "
                    "budget; no trustworthy verdict available"
                )
            chunks.append(chunk)
    if expected_size is not None and total != expected_size:
        return None, None
    return hasher.hexdigest(), (b"".join(chunks) if chunks is not None else None)


def _snapshot_regular_file(
    dir_fd: int,
    name: str,
    rel_path: str,
    *,
    reference: Optional[Dict[str, _WorktreeEntry]] = None,
    collect_limit: Optional[int] = None,
) -> Tuple[_WorktreeEntry, Optional[bytes]]:
    file_fd = _open_nofollow(name, os.O_RDONLY, dir_fd=dir_fd)
    try:
        fst = os.fstat(file_fd)
        if not stat.S_ISREG(fst.st_mode):
            raise OSError("entry changed from regular file")
        perm = stat.S_IMODE(fst.st_mode)
        ref_entry = reference.get(rel_path) if reference is not None else None
        if reference is None:
            digest, content = _hash_fd_bounded(file_fd, None, collect_limit=collect_limit)
        elif (
            ref_entry is not None
            and ref_entry[0] == "file"
            and ref_entry[1] == fst.st_size
            and ref_entry[3] == perm
        ):
            digest, content = _hash_fd_bounded(file_fd, fst.st_size)
        else:
            digest, content = None, None
        return ("file", fst.st_size, digest, perm), content
    finally:
        os.close(file_fd)


def _snapshot_disposable_tree(
    clone_path: Path,
    *,
    reference: Optional[Dict[str, _WorktreeEntry]] = None,
    gitignores: Optional[Dict[str, bytes]] = None,
    git_meta_reference: Optional[Dict[str, _WorktreeEntry]] = None,
) -> Tuple[Dict[str, _WorktreeEntry], Dict[str, _WorktreeEntry]]:
    """Snapshot worktree and integrity-critical ``.git`` metadata without running ``git``."""

    snapshot: Dict[str, _WorktreeEntry] = {}
    git_meta: Dict[str, _WorktreeEntry] = {}
    added_path_bytes = 0
    gitignore_bytes = 0
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)

    def _charge_new_path(rel_path: str, ref: Optional[Dict[str, _WorktreeEntry]]) -> None:
        nonlocal added_path_bytes
        if ref is None or rel_path in ref:
            return
        added_path_bytes += len(rel_path.encode("utf-8")) + 2
        if added_path_bytes > MAX_CHANGED_FILE_NAMES_BYTES:
            raise NoTrustworthyVerdictError(
                "disposable Devin CLI checkout has too many new paths after "
                "the review; no trustworthy verdict available"
            )

    def _walk(
        dir_fd: int,
        prefix: str,
        target: Dict[str, _WorktreeEntry],
        ref: Optional[Dict[str, _WorktreeEntry]],
        *,
        allow_symlinks: bool,
        skip_root_git: bool = False,
        collect_gitignores: bool = False,
    ) -> None:
        nonlocal gitignore_bytes
        with os.scandir(dir_fd) as entries:
            for entry in entries:
                name = entry.name
                mode = entry.stat(follow_symlinks=False).st_mode
                if skip_root_git and prefix == "" and name == ".git":
                    if not stat.S_ISDIR(mode):
                        raise OSError("disposable checkout .git is not a directory")
                    continue
                rel_path = f"{prefix}/{name}" if prefix else name
                _charge_new_path(rel_path, ref)
                if stat.S_ISDIR(mode):
                    target[rel_path] = ("dir",)
                    child_fd = _open_nofollow(name, dir_flags, dir_fd=dir_fd)
                    try:
                        if not stat.S_ISDIR(os.fstat(child_fd).st_mode):
                            raise OSError("entry changed from directory")
                        _walk(
                            child_fd,
                            rel_path,
                            target,
                            ref,
                            allow_symlinks=allow_symlinks,
                            collect_gitignores=collect_gitignores,
                        )
                    finally:
                        os.close(child_fd)
                elif allow_symlinks and stat.S_ISLNK(mode):
                    target[rel_path] = ("symlink", os.readlink(name, dir_fd=dir_fd))
                elif stat.S_ISREG(mode):
                    collect = (
                        _MAX_GITIGNORE_TOTAL_BYTES - gitignore_bytes
                        if collect_gitignores and ref is None and name == ".gitignore"
                        else None
                    )
                    item, content = _snapshot_regular_file(
                        dir_fd,
                        name,
                        rel_path,
                        reference=ref,
                        collect_limit=collect,
                    )
                    if content is not None and gitignores is not None:
                        gitignore_bytes += len(content)
                        gitignores[rel_path] = content
                    target[rel_path] = item
                else:
                    raise OSError("unexpected special file in disposable checkout")

    with contextlib.ExitStack() as stack:
        root_fd = _open_nofollow(str(clone_path), dir_flags)
        stack.callback(os.close, root_fd)
        if not stat.S_ISDIR(os.fstat(root_fd).st_mode):
            raise OSError("disposable checkout root is not a directory")
        _walk(
            root_fd,
            "",
            snapshot,
            reference,
            allow_symlinks=True,
            skip_root_git=True,
            collect_gitignores=gitignores is not None,
        )
        git_fd = _open_nofollow(".git", dir_flags, dir_fd=root_fd)
        stack.callback(os.close, git_fd)
        if not stat.S_ISDIR(os.fstat(git_fd).st_mode):
            raise OSError("disposable checkout .git is not a directory")
        for name in _GIT_META_ROOT_ENTRIES:
            try:
                st = os.lstat(name, dir_fd=git_fd)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(st.st_mode):
                git_meta[name] = ("dir",)
                sub_fd = _open_nofollow(name, dir_flags, dir_fd=git_fd)
                stack.callback(os.close, sub_fd)
                if not stat.S_ISDIR(os.fstat(sub_fd).st_mode):
                    raise OSError("git metadata entry changed from directory")
                _walk(sub_fd, name, git_meta, git_meta_reference, allow_symlinks=False)
            elif stat.S_ISREG(st.st_mode):
                git_meta[name], _ = _snapshot_regular_file(
                    git_fd, name, name, reference=git_meta_reference
                )
            else:
                raise OSError("unexpected special file in disposable .git metadata")
        for parts in _GIT_META_NESTED_FILES:
            parent_fd = git_fd
            found = True
            for dirname in parts[:-1]:
                try:
                    next_fd = _open_nofollow(dirname, dir_flags, dir_fd=parent_fd)
                except FileNotFoundError:
                    found = False
                    break
                stack.callback(os.close, next_fd)
                if not stat.S_ISDIR(os.fstat(next_fd).st_mode):
                    raise OSError("git metadata parent is not a directory")
                parent_fd = next_fd
            if not found:
                continue
            rel_path = "/".join(parts)
            try:
                git_meta[rel_path], _ = _snapshot_regular_file(
                    parent_fd, parts[-1], rel_path, reference=git_meta_reference
                )
            except FileNotFoundError:
                continue
    return snapshot, git_meta


def _read_checkout_ignorecase(clone_path: Path) -> str:
    """Read ``core.ignorecase`` from the clean pre-review clone."""

    proc = subprocess.run(
        ["git", "-C", str(clone_path), "config", "--bool", "--get", "core.ignorecase"],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    return "true" if proc.returncode == 0 and proc.stdout.strip().lower() == "true" else "false"


def _check_ignored_by_gitignores(
    gitignores: Dict[str, bytes],
    rel_paths: Sequence[str],
    *,
    ignorecase: str = "false",
) -> set[str]:
    """Return the subset of ``rel_paths`` ignored by pre-review ``.gitignore`` files."""

    if not rel_paths or not gitignores:
        return set()
    payload = ("\0".join(rel_paths) + "\0").encode("utf-8")
    if len(payload) > MAX_CHANGED_FILE_NAMES_BYTES:
        raise NoTrustworthyVerdictError(
            "disposable Devin CLI checkout has too many new paths after the "
            "review; no trustworthy verdict available"
        )
    with tempfile.TemporaryDirectory(prefix="code-mower-ignore-check-") as tmp:
        root = Path(tmp)
        empty_git_dir = root / "git"
        work_tree = root / "work"
        (empty_git_dir / "objects").mkdir(parents=True)
        (empty_git_dir / "refs").mkdir(parents=True)
        (empty_git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
        work_tree.mkdir()
        for rel_path, content in gitignores.items():
            dest = work_tree / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        cmd = [
            "git",
            f"--git-dir={empty_git_dir}",
            f"--work-tree={work_tree}",
            "-c",
            "core.excludesFile=/dev/null",
            "-c",
            f"core.ignorecase={ignorecase}",
            "check-ignore",
            "--no-index",
            "--stdin",
            "-z",
        ]
        git_env = {
            "PATH": os.environ.get("PATH", ""),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }
        proc = subprocess.run(
            cmd,
            cwd=work_tree,
            input=payload,
            capture_output=True,
            check=False,
            timeout=30,
            env=git_env,
        )
    if proc.returncode not in (0, 1):
        raise subprocess.CalledProcessError(
            proc.returncode,
            cmd,
            output=proc.stdout,
            stderr=proc.stderr,
        )
    return {item for item in proc.stdout.decode("utf-8", errors="strict").split("\0") if item}


def _verify_disposable_checkout_after(
    clone_path: Path,
    before_snapshot: Dict[str, _WorktreeEntry],
    before_git_meta: Dict[str, _WorktreeEntry],
    before_gitignores: Dict[str, bytes],
    *,
    ignorecase: str = "false",
) -> None:
    """Verify the disposable clone after Devin finishes without running ``git`` in it."""

    dirty_msg = (
        "disposable Devin CLI checkout has uncommitted changes after "
        "the review; no trustworthy verdict available"
    )
    try:
        after_snapshot, after_git_meta = _snapshot_disposable_tree(
            clone_path,
            reference=before_snapshot,
            git_meta_reference=before_git_meta,
        )
    except (OSError, RecursionError, ValueError) as exc:
        raise NoTrustworthyVerdictError(
            "could not verify the disposable Devin CLI checkout after the "
            "review; no trustworthy verdict available"
        ) from exc

    if after_git_meta != before_git_meta:
        raise NoTrustworthyVerdictError(dirty_msg)
    if any(
        part in _WORKSPACE_AGENT_CONFIG_NAMES
        for rel in after_snapshot
        for part in rel.split("/")
    ):
        raise NoTrustworthyVerdictError(
            "disposable Devin CLI checkout contains workspace agent "
            "configuration after the review; no trustworthy verdict available"
        )
    if any(after_snapshot.get(rel) != entry for rel, entry in before_snapshot.items()):
        raise NoTrustworthyVerdictError(dirty_msg)

    added_paths = sorted(set(after_snapshot) - set(before_snapshot))
    if not added_paths:
        return
    if any(
        ".git" in rel.split("/")
        or rel.startswith(":")
        or after_snapshot[rel][0] == "symlink"
        for rel in added_paths
    ):
        raise NoTrustworthyVerdictError(dirty_msg)

    added_files = [rel for rel in added_paths if after_snapshot[rel][0] == "file"]
    added_dirs = [rel for rel in added_paths if after_snapshot[rel][0] == "dir"]
    nonempty_dirs: set[str] = set()
    for rel in added_files:
        parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
        while parent:
            nonempty_dirs.add(parent)
            parent = parent.rsplit("/", 1)[0] if "/" in parent else ""
    paths_to_check = added_files + [f"{rel}/" for rel in added_dirs if rel not in nonempty_dirs]

    try:
        ignored = _check_ignored_by_gitignores(
            before_gitignores,
            paths_to_check,
            ignorecase=ignorecase,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError) as exc:
        raise NoTrustworthyVerdictError(
            "could not verify the disposable Devin CLI checkout after the "
            "review; no trustworthy verdict available"
        ) from exc
    if not set(paths_to_check).issubset(ignored):
        raise NoTrustworthyVerdictError(dirty_msg)


def _verify_disposable_checkout(clone_path: Path, head_sha: str, when: str) -> None:
    """Fail closed unless the disposable clone is clean at the exact head.

    Failure text is metadata only: the disposable path is never named.
    """

    try:
        cloned_head = local_head_sha(clone_path)
        status = working_tree_status(clone_path)
        # Sparse-excluded paths are invisible to status, so check them directly.
        has_agent_config = _has_workspace_agent_config(clone_path)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        raise NoTrustworthyVerdictError(
            f"could not verify the disposable Devin CLI checkout {when} the "
            "review; no trustworthy verdict available"
        ) from exc
    if cloned_head.lower() != head_sha.lower():
        raise NoTrustworthyVerdictError(
            f"disposable Devin CLI checkout is not at the reviewed head {when} "
            f"the review: {head_sha} -> {cloned_head}"
        )
    if status.strip():
        raise NoTrustworthyVerdictError(
            f"disposable Devin CLI checkout has uncommitted changes {when} the "
            "review; no trustworthy verdict available"
        )
    if has_agent_config:
        raise NoTrustworthyVerdictError(
            f"disposable Devin CLI checkout contains workspace agent "
            f"configuration {when} the review; no trustworthy verdict available"
        )


# Workspace-level agent configuration the Devin CLI loads from its working
# directory: rules, skills, hooks, and MCP servers, natively or imported from
# other agents. The PR author controls every file at the reviewed head, so the
# disposable checkout never materializes these paths, as files, directories,
# or symlinks. Entries are bare names matched at any depth, so no PR-controlled
# parent symlink can redirect them; the diff under review still shows their
# changes. ``.github`` is excluded whole because it can hold Copilot skills.
_WORKSPACE_AGENT_CONFIG_EXCLUDES = (
    ".devin",
    ".devin-plugin",
    ".devinignore",
    ".windsurf",
    ".windsurfrules",
    ".windsurfignore",
    ".codeiumignore",
    ".codeium",
    ".claude",
    ".claude-plugin",
    "CLAUDE.md",
    "CLAUDE.local.md",
    "AGENTS.md",
    "AGENTS.local.md",
    "AGENT.md",
    ".agents",
    ".cursor",
    ".cursorrules",
    ".codex",
    ".kiro",
    ".zed",
    "opencode.json",
    ".mcp.json",
    "mcp.json",
    ".github",
)
_WORKSPACE_AGENT_CONFIG_SPARSE = "/*\n" + "".join(
    f"!{entry}\n" for entry in _WORKSPACE_AGENT_CONFIG_EXCLUDES
)
_WORKSPACE_AGENT_CONFIG_NAMES = frozenset(_WORKSPACE_AGENT_CONFIG_EXCLUDES)


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def _has_workspace_agent_config(clone_path: Path) -> bool:
    """Report any excluded agent-config path anywhere in the checkout."""

    for dirpath, dirnames, filenames in os.walk(clone_path, onerror=_raise_walk_error):
        if Path(dirpath) == clone_path:
            dirnames[:] = [name for name in dirnames if name != ".git"]
        if _WORKSPACE_AGENT_CONFIG_NAMES.intersection(dirnames + filenames):
            return True
    return False

# Every configuration import the Devin CLI offers, switched off in the isolated
# user config as a backstop for workspace sources the excludes above miss.
_DEVIN_CONFIG_IMPORT_SOURCES = (
    "agents_standard",
    "cursor",
    "windsurf",
    "claude",
    "copilot",
    "codex",
    "kiro",
    "opencode",
    "zed",
    "cloud",
)
_DEVIN_CREDENTIALS_RELPATH = "devin/credentials.toml"
_XDG_KINDS = ("DATA", "CONFIG", "CACHE", "STATE")
# Top-level operator user-config keys that only add capability or set
# preferences, so leaving them out of the isolated home never loosens a
# restriction. Any other key (``permissions``, ``sandbox``, ``hooks``, or one
# this list does not know) fails closed rather than being dropped or relocated.
_DEVIN_DROPPABLE_OPERATOR_CONFIG_KEYS = frozenset(
    ("agent", "theme_mode", "read_config_from", "mcpServers")
)


def _prepare_isolated_devin_home(base_dir: Path) -> Dict[str, str]:
    """Build a throwaway HOME holding only the Devin CLI login.

    The operator's real home carries other agents' credentials and global
    hooks, MCP servers, and plugins. Only ``credentials.toml`` is copied from
    the operator's data directory; the child's ``XDG_DATA_HOME`` points at the
    isolated home so the CLI finds it there. An operator user config that is
    not strict JSON, or that sets anything outside
    ``_DEVIN_DROPPABLE_OPERATOR_CONFIG_KEYS``, fails closed so no operator
    restriction is silently lost, and the real home is denied by absolute
    path. Failure text is metadata only.
    """

    raw_data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    raw_home = os.environ.get("HOME", "").strip()
    raw_config_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if raw_data_home:
        data_home: Optional[Path] = Path(raw_data_home)
    else:
        data_home = Path(raw_home) / ".local" / "share" if raw_home else None
    if raw_config_home:
        config_home: Optional[Path] = Path(raw_config_home)
    else:
        config_home = Path(raw_home) / ".config" if raw_home else None
    try:
        home_env = prepare_ephemeral_audit_home(
            base_dir,
            provider="devin",
            source_home=data_home,
            auth_relpaths=(_DEVIN_CREDENTIALS_RELPATH,),
        )
        operator_config = (
            config_home / "devin" / "config.json" if config_home is not None else None
        )
        try:
            if operator_config is not None:
                os.lstat(operator_config)
        except FileNotFoundError:
            operator_config = None
        if operator_config is not None:
            loaded = json.loads(operator_config.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict) or not set(loaded).issubset(
                _DEVIN_DROPPABLE_OPERATOR_CONFIG_KEYS
            ):
                raise ValueError("Devin user config sets non-droppable keys")
        home = Path(home_env["HOME"])
        config: Dict[str, Any] = {
            "read_config_from": dict.fromkeys(_DEVIN_CONFIG_IMPORT_SOURCES, False)
        }
        # Relocating HOME retargets every ``~`` deny rule, so hide the real
        # home by absolute path instead; the audit's temp tree must lie outside
        # it. Sandboxed commands may not read any Devin login, copied or not.
        if not raw_home:
            raise ValueError("HOME is unset")
        real_homes = {
            path
            for raw in [raw_home]
            + [os.environ.get(f"XDG_{kind}_HOME", "").strip() for kind in _XDG_KINDS]
            if raw
            for path in (Path(raw), Path(raw).resolve())
        }
        if any(
            home.resolve().is_relative_to(real) or set(str(real)) & set("*?[]{}()")
            for real in real_homes
        ):
            raise ValueError("isolated Devin home cannot be separated from HOME")
        config["permissions"] = {
            "deny": [
                f"{scope}({real}/**)"
                for real in sorted(real_homes)
                for scope in ("Read", "Write")
            ]
            + [f"Read(/**/{_DEVIN_CREDENTIALS_RELPATH})"]
        }
        config_path = home / ".config" / "devin" / "config.json"
        config_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        config_path.write_text(json.dumps(config), encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise NoTrustworthyVerdictError(
            "could not prepare an isolated home for the Devin CLI review (the "
            "Devin user config must be strict JSON setting only droppable "
            "keys); no trustworthy verdict available"
        ) from exc
    home_env["XDG_DATA_HOME"] = str(home)
    return home_env


@contextlib.contextmanager
def _disposable_head_checkout(repo_path: Path, head_sha: str) -> Iterator[Path]:
    """Yield a credential-free throwaway clone detached at ``head_sha``.

    The reusable audit checkout is trusted state: it is where the exact head and
    diff are computed and where cleanliness is re-verified afterwards. Running
    the provider there would let a persistent write to an ignored file or to git
    metadata survive the audit unnoticed by ``git status``. Devin therefore runs
    against a disposable copy that is deleted unconditionally, whatever the run
    does. Objects are copied rather than hardlinked or borrowed through
    alternates, so the copy shares no storage with the trusted checkout, and the
    clone keeps no remote, so it carries no credentials or push target.
    """

    root = Path(tempfile.mkdtemp(prefix="code-mower-devin-cli-head-"))
    try:
        # An empty template keeps any ambient init.templateDir hooks out of the
        # tree the provider runs in.
        template_dir = root / "empty-template"
        template_dir.mkdir()
        clone_path = root / "head"
        try:
            run_git(
                root,
                [
                    "-c",
                    "credential.helper=",
                    "clone",
                    "--quiet",
                    "--no-hardlinks",
                    "--no-checkout",
                    f"--template={template_dir}",
                    str(repo_path),
                    str(clone_path),
                ],
                timeout=_DISPOSABLE_CLONE_TIMEOUT_SECONDS,
            )
            run_git(clone_path, ["remote", "remove", "origin"], timeout=30)
            sparse_file = clone_path / ".git" / "info" / "sparse-checkout"
            sparse_file.parent.mkdir(parents=True, exist_ok=True)
            sparse_file.write_text(_WORKSPACE_AGENT_CONFIG_SPARSE, encoding="utf-8")
            run_git(
                clone_path,
                ["-c", "core.sparseCheckout=true", "checkout", "--quiet", "--detach", head_sha],
                timeout=120,
            )
            remotes = run_git(clone_path, ["remote"], timeout=30).stdout.strip()
        except (
            subprocess.CalledProcessError,
            subprocess.TimeoutExpired,
            OSError,
        ) as exc:
            # Metadata only: neither git's output nor the local paths involved
            # may reach exceptions, comments, or artifacts.
            raise NoTrustworthyVerdictError(
                "could not prepare a disposable exact-head checkout for the "
                "Devin CLI review; no trustworthy verdict available"
            ) from exc
        if remotes:
            raise NoTrustworthyVerdictError(
                "disposable Devin CLI checkout still has a remote configured; "
                "no trustworthy verdict available"
            )
        if (clone_path / ".git" / "objects" / "info" / "alternates").exists():
            raise NoTrustworthyVerdictError(
                "disposable Devin CLI checkout borrows objects from the audit "
                "checkout; no trustworthy verdict available"
            )
        # Checked here rather than through verify_checkout_at_head so the
        # failure text stays metadata-only and never names a local path.
        _verify_disposable_checkout(clone_path, head_sha, "before")
        yield clone_path
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _run_devin_cli(
    *,
    command: str,
    prompt: str,
    model: str,
    cwd: Path,
    timeout: int,
    max_stdout_bytes: Optional[int] = None,
    max_stderr_bytes: Optional[int] = None,
) -> tuple[str, int, float]:
    # Resolved at call time so the module-level bounds stay overridable.
    max_stdout_bytes = (
        MAX_DEVIN_STDOUT_BYTES if max_stdout_bytes is None else max_stdout_bytes
    )
    max_stderr_bytes = (
        MAX_DEVIN_STDERR_BYTES if max_stderr_bytes is None else max_stderr_bytes
    )
    with tempfile.TemporaryDirectory(prefix="code-mower-devin-cli-") as tmp:
        prompt_path = Path(tmp) / "audit.prompt"
        prompt_path.write_text(prompt, encoding="utf-8")
        prompt_path.chmod(0o600)

        argv = [
            command,
            "--prompt-file",
            str(prompt_path),
            "--print",
            "--sandbox",
            "--permission-mode",
            "auto",
            "--respect-workspace-trust",
            "false",
        ]
        if model:
            argv.extend(["--model", model])

        child_env = build_allowlisted_child_env(
            ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM"),
            home_env=_prepare_isolated_devin_home(Path(tmp) / "home-root"),
        )

        started = time.monotonic()
        result = _stream_bounded_process(
            argv,
            cwd=cwd,
            env=child_env,
            timeout=timeout,
            max_stdout_bytes=max_stdout_bytes,
            max_stderr_bytes=max_stderr_bytes,
            stop_on_stdout_overflow=True,
            stop_on_stderr_overflow=True,
        )
        duration = time.monotonic() - started

        # Every failure reason below is metadata only: no captured byte of the
        # provider's stdout or stderr may reach exceptions, comments, or
        # artifacts.
        if result.timed_out:
            raise NoTrustworthyVerdictError(
                f"Devin CLI timed out after {timeout}s; no trustworthy verdict available"
            )
        if result.stdout_truncated:
            raise NoTrustworthyVerdictError(
                f"Devin CLI stdout exceeded the {max_stdout_bytes} byte capture "
                "limit; no trustworthy verdict available"
            )
        if result.stderr_truncated:
            raise NoTrustworthyVerdictError(
                f"Devin CLI stderr exceeded the {max_stderr_bytes} byte capture "
                "limit; no trustworthy verdict available"
            )
        # Raw stderr is captured only for subprocess plumbing; it is never
        # returned to callers so it cannot reach comments or artifacts.
        return (
            result.stdout.decode("utf-8", errors="replace"),
            result.returncode if result.returncode is not None else 1,
            duration,
        )


def _parse_devin_output(
    stdout: str,
    changed_files: set[str],
) -> DevinCliVerdict:
    if not stdout.strip():
        return _unknown_verdict("Devin CLI produced no output")
    data = _extract_json(stdout)
    if data is None:
        return _unknown_verdict("Devin CLI output did not contain a JSON verdict")
    return _validate_devin_cli_verdict(data, changed_files)


@dataclass
class AuditConfig:
    github_token: str
    repo: str
    pr_number: int
    repo_paths: Dict[str, Path]
    command: str = DEFAULT_DEVIN_COMMAND
    model: str = ""
    base_ref: str = DEFAULT_BASE_REF
    timeout: int = DEFAULT_TIMEOUT_SECONDS
    max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES
    max_diff_hard_limit_bytes: int = DEFAULT_MAX_DIFF_HARD_LIMIT_BYTES
    dry_run: bool = False
    prompt_lenses: Tuple[str, ...] = field(default_factory=lambda: DEFAULT_PROMPT_LENSES)
    prompt_dir: Optional[Path] = None
    actions_run_id: Optional[str] = None
    calibration_badge: str = ""


@dataclass
class AuditResult:
    repo: str
    pr_number: int
    head_sha_start: str
    head_sha_end: str
    verdict: str
    trailer: str
    comment_body: str
    duration_seconds: float
    posted_comment_url: Optional[str] = None
    verdict_artifact_path: Optional[Path] = None


def _build_comment(
    *,
    provider_name: str,
    head_sha: str,
    verdict_text: str,
    trailer: str,
    merge_authority: bool = False,
    actions_run_id: Optional[str] = None,
    diff_notice: str = "",
    context_notice: str = "",
    calibration_badge: str = "",
) -> str:
    header = format_audit_comment_header(
        provider_name=provider_name,
        head_sha=head_sha,
        merge_authority=merge_authority,
        actions_run_id=actions_run_id,
        diff_notice=diff_notice,
        context_notice=context_notice,
        calibration_badge=calibration_badge,
    )
    body = f"{header}\n{verdict_text}\n\n{trailer}"
    return limit_comment_body(body, trailer, provider_name=provider_name)


def _post_audit_comment(
    repo: str,
    pr_number: int,
    body: str,
    *,
    token: str,
    actions_run_id: Optional[str],
) -> tuple[Dict[str, Any], str]:
    posted = post_pr_comment(repo, pr_number, body, token=token)
    if not actions_run_id:
        return posted, body
    bound_body = bind_actions_run_comment_id(body, posted.get("id"))
    return posted, bound_body


def _write_artifact(
    lane_id: str,
    repo: str,
    pr_number: int,
    head_sha_start: str,
    head_sha_end: str,
    verdict: str,
    trailer: str,
    comment_body: str,
    duration_seconds: float,
    findings: Optional[Sequence[Dict[str, Any]]] = None,
) -> Optional[Path]:
    return write_audit_verdict_artifact(
        lane_id=lane_id,
        repo=repo,
        pr_number=pr_number,
        head_sha_start=head_sha_start,
        head_sha_end=head_sha_end,
        verdict=verdict.lower(),
        trailer=trailer,
        comment_body=comment_body,
        duration_seconds=duration_seconds,
        findings=findings,
    )


def _do_audit_pr(config: AuditConfig) -> AuditResult:
    """Run a non-interactive Devin CLI audit and post the verdict."""
    pr_meta = fetch_pull_request(config.repo, config.pr_number, token=config.github_token)
    pr_head_sha = str(pr_meta.get("head", {}).get("sha") or "")
    if not pr_head_sha:
        raise ValueError("GitHub pull request response did not include head.sha")

    pr_author = str(((pr_meta.get("user") or {}).get("login")) or "").strip()
    if pr_author and _is_excluded_author(pr_author):
        raise AuthorExcludedError(
            f"PR author {pr_author!r} is excluded from the Devin CLI reviewer lane"
        )

    if str(pr_meta.get("head", {}).get("repo", {}).get("full_name") or "") != config.repo:
        raise ValueError("PR head repository does not match the target repository")

    repo_path = validate_repo_path_for_wrapper(config.repo_paths, config.repo)
    if not repo_path.is_dir():
        raise ValueError(f"PR head checkout does not exist: {repo_path}")

    # The reviewer lane has no dirty-checkout escape hatch: the checkout must be
    # clean at the exact head before the provider runs and clean afterwards, so
    # a verdict is only ever produced for the committed tree it claims to review.
    verify = verify_checkout_at_head(
        repo_path,
        expected_head_sha=pr_head_sha,
        purpose="Devin CLI review",
        dirty_remediation="commit or stash them before running this reviewer lane",
    )
    head_sha_start = verify["local_head_sha"]

    pr_base = pr_meta.get("base") if isinstance(pr_meta.get("base"), dict) else {}
    pr_base_ref = pr_base.get("ref") or ""
    fetched_base = _resolve_base_ref(
        repo_path,
        config.base_ref,
        expected_base_sha=pr_base.get("sha"),
        expected_base_ref=pr_base_ref,
        revalidate_base_sha=(
            (lambda: fetch_branch_head_sha(config.repo, pr_base_ref, token=config.github_token))
            if isinstance(pr_base_ref, str) and pr_base_ref.strip()
            else None
        ),
    )
    from .provider_runners.github_pr import fetch_issue_comments
    from .provider_runners.lineage import acquire
    from .provider_runners.pr_worktree import ensure_pr_base_commit
    from .audit_labeler_lib import lineage_snapshot
    ensure_pr_base_commit(repo_path, pr_meta)
    admission_target = None

    def fetch_lineage_history():
        nonlocal admission_target
        # acquire calls this only after validating immutable policy, reviewer
        # configuration and the complete fetched target. Earlier errors stay hard.
        admission_target, _, _ = lineage_snapshot(config.repo, config.pr_number, pr_meta)
        try:
            return fetch_issue_comments(config.repo, config.pr_number, token=config.github_token)
        except (RuntimeError, OSError) as exc:
            raise ContractError("Authoritative lineage history unreadable") from exc

    try:
        acquire(config.repo, config.pr_number, pr_meta, checkout=repo_path, base_sha=fetched_base,
            fetch_comments=fetch_lineage_history,
            reviewer="devin", reviewer_accounts=("devin-ai-integration", "devin-ai-integration[bot]",
                                                 "devin-cli-audit-bot", "devin-cli-audit-bot[bot]"))
    except ContractError:
        if admission_target is None:
            raise
        raise LineageRefusalError(admission_target, fetched_base,
            pr_meta.get("base", {}).get("sha"), repo_path) from None
    diff, changed_files_tuple = _resolve_diff(
        repo_path,
        config.pr_number,
        config.base_ref,
        head_sha_start,
        config.max_diff_bytes,
        config.max_diff_hard_limit_bytes,
        fetched_base_ref=fetched_base,
    )

    prompt, diagnostics = build_prompt(
        repo=config.repo,
        pr_number=config.pr_number,
        pr_meta=pr_meta,
        head_sha=head_sha_start,
        diff=diff,
        prompt_lenses=config.prompt_lenses,
        prompt_dir=config.prompt_dir,
        max_diff_bytes=config.max_diff_bytes,
        max_diff_hard_limit_bytes=config.max_diff_hard_limit_bytes,
    )

    changed_files = set(changed_files_tuple)

    command = _resolve_command() if config.command == DEFAULT_DEVIN_COMMAND else config.command
    model = config.model or _resolve_model()

    # Devin never runs in the reusable audit checkout: it reviews a disposable
    # copy of the exact head that is discarded on every path out of this block.
    with _disposable_head_checkout(repo_path, head_sha_start) as review_path:
        before_gitignores: Dict[str, bytes] = {}
        try:
            before_snapshot, before_git_meta = _snapshot_disposable_tree(
                review_path,
                gitignores=before_gitignores,
            )
            before_ignorecase = _read_checkout_ignorecase(review_path)
        except (OSError, RecursionError, subprocess.TimeoutExpired) as exc:
            raise NoTrustworthyVerdictError(
                "could not verify the disposable Devin CLI checkout before the "
                "review; no trustworthy verdict available"
            ) from exc

        stdout, returncode, duration = _run_devin_cli(
            command=command,
            prompt=prompt,
            model=model,
            cwd=review_path,
            timeout=config.timeout,
        )

        if returncode != 0:
            # A non-zero returncode means the Devin CLI did not produce a
            # bounded review. Treat this as UNKNOWN/needs-audit rather than
            # PASS.
            raise NoTrustworthyVerdictError(
                f"Devin CLI exited with code {returncode}; no trustworthy verdict available"
            )

        parsed = _parse_devin_output(stdout, changed_files)

        # The disposable copy is the tree Devin actually reviewed, so it is
        # what must still be pristine at the exact head for a PASS to mean
        # anything. Never run git against review_path after Devin finishes.
        _verify_disposable_checkout_after(
            review_path,
            before_snapshot,
            before_git_meta,
            before_gitignores,
            ignorecase=before_ignorecase,
        )

    # Re-verify exact head and cleanliness of the trusted audit checkout after
    # the model run before any PASS can be posted.
    head_sha_end = local_head_sha(repo_path)
    if head_sha_end.lower() != head_sha_start.lower():
        raise StaleHeadError(
            f"PR head moved during Devin CLI audit: {head_sha_start} -> {head_sha_end}"
        )
    if working_tree_status(repo_path).strip():
        raise NoTrustworthyVerdictError(
            "local checkout has uncommitted changes after Devin CLI review"
        )

    # Also re-fetch from GitHub to detect a superseding push.
    current_meta = fetch_pull_request(config.repo, config.pr_number, token=config.github_token)
    current_head = str(current_meta.get("head", {}).get("sha") or "")
    if current_head and current_head.lower() != head_sha_start.lower():
        raise StaleHeadError(
            f"PR head moved on GitHub during the audit: {head_sha_start} -> {current_head}"
        )

    if parsed.verdict == "PASS":
        trailer = PASS_TRAILER
        verdict_text = _render_pass_prose(parsed.summary)
    elif parsed.verdict == "BLOCKED":
        trailer = BLOCKED_TRAILER
        verdict_text = parsed.prose
    else:
        trailer = NEEDS_TRAILER
        verdict_text = _render_unknown_prose(
            parsed.mismatch_note or "Devin CLI returned an unusable verdict"
        )

    diff_notice = (
        f"local checkout diff; {diagnostics['included_diff_bytes']} of "
        f"{diagnostics['full_diff_bytes']} bytes"
    )
    if diagnostics.get("adaptive_expanded"):
        diff_notice += (
            "; expanded above the normal target "
            f"({diagnostics['max_diff_bytes']} bytes) within the hard limit "
            f"({diagnostics['max_diff_hard_limit_bytes']} bytes)"
        )
    context_notice = (
        "read-only review in a disposable exact-head checkout; prompt file with "
        "mode 0600, empty stdin, no source-edit tools"
    )

    comment_body = _build_comment(
        provider_name="Devin CLI",
        head_sha=head_sha_end,
        verdict_text=verdict_text,
        trailer=trailer,
        actions_run_id=config.actions_run_id,
        diff_notice=diff_notice,
        context_notice=context_notice,
        calibration_badge=config.calibration_badge,
    )

    if not config.dry_run:
        _, comment_body = _post_audit_comment(
            config.repo,
            config.pr_number,
            comment_body,
            token=config.github_token,
            actions_run_id=config.actions_run_id,
        )

    artifact_path = _write_artifact(
        lane_id="devin_cli",
        repo=config.repo,
        pr_number=config.pr_number,
        head_sha_start=head_sha_start,
        head_sha_end=head_sha_end,
        verdict=parsed.verdict,
        trailer=trailer,
        comment_body=comment_body,
        duration_seconds=duration,
        findings=parsed.findings if parsed.verdict in {"PASS", "BLOCKED"} else None,
    )

    return AuditResult(
        repo=config.repo,
        pr_number=config.pr_number,
        head_sha_start=head_sha_start,
        head_sha_end=head_sha_end,
        verdict=parsed.verdict,
        trailer=trailer,
        comment_body=comment_body,
        duration_seconds=duration,
        posted_comment_url=None if config.dry_run else None,
        verdict_artifact_path=artifact_path,
    )




def audit_pr(config: AuditConfig) -> AuditResult:
    """Run a non-interactive Devin CLI audit and post the verdict."""
    try:
        return _do_audit_pr(config)
    except (
        LineageRefusalError,
        AuthorExcludedError,
        StaleHeadError,
        NoTrustworthyVerdictError,
        MalformedOutputError,
        ProviderWorkspaceError,
    ) as exc:
        reason = str(exc)
        head_sha = ""
        if isinstance(exc, LineageRefusalError):
            from .audit_labeler_lib import lineage_snapshot
            try:
                current = fetch_pull_request(config.repo, config.pr_number, token=config.github_token)
                target, _, _ = lineage_snapshot(config.repo, config.pr_number, current)
                pinned_base = run_git(exc.checkout,
                    ["rev-parse", "--verify", f"{exc.base_sha}^{{commit}}"], timeout=30).stdout.strip()
                if (target != exc.target or exc.observed_base != exc.base_sha
                        or current.get("base", {}).get("sha") != exc.base_sha
                        or current.get("head", {}).get("repo", {}).get("full_name") != config.repo
                        or pinned_base != exc.base_sha):
                    raise ContractError("Refusal target or pinned base changed")
                verify_checkout_at_head(exc.checkout, expected_head_sha=target.head_sha,
                    purpose="Devin CLI refusal diagnostic", dirty_remediation="restore the exact checkout")
            except (ContractError, RuntimeError, OSError, subprocess.SubprocessError):
                raise ContractError("Lineage refusal target or pinned base unavailable or changed; no diagnostic published") from None
            head_sha = target.head_sha
        else:
            try:
                pr_meta = fetch_pull_request(config.repo, config.pr_number, token=config.github_token)
                head_sha = str(pr_meta.get("head", {}).get("sha") or "")
            except Exception:
                head_sha = ""
        if not head_sha:
            # Without a trusted PR-head context no comment can be posted
            # safely; surface a hard configuration error instead.
            raise
        # Always render a bounded UNKNOWN comment body, even in dry-run mode,
        # so the needs-audit trailer is observable without posting.
        comment_body = _build_comment(
            provider_name="Devin CLI",
            head_sha=head_sha,
            verdict_text=_render_unknown_prose(reason),
            trailer=NEEDS_TRAILER,
            actions_run_id=config.actions_run_id,
            calibration_badge=config.calibration_badge,
        )
        artifact_path: Optional[Path] = None
        if not config.dry_run:
            _, comment_body = _post_audit_comment(
                config.repo,
                config.pr_number,
                comment_body,
                token=config.github_token,
                actions_run_id=config.actions_run_id,
            )
            artifact_path = _write_artifact(
                lane_id="devin_cli",
                repo=config.repo,
                pr_number=config.pr_number,
                head_sha_start=head_sha,
                head_sha_end=head_sha,
                verdict="unknown",
                trailer=NEEDS_TRAILER,
                comment_body=comment_body,
                duration_seconds=0.0,
            )
        return AuditResult(
            repo=config.repo,
            pr_number=config.pr_number,
            head_sha_start=head_sha,
            head_sha_end=head_sha,
            verdict="UNKNOWN",
            trailer=NEEDS_TRAILER,
            comment_body=comment_body,
            duration_seconds=0.0,
            verdict_artifact_path=artifact_path,
        )
def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/repo")
    parser.add_argument("--pr", type=int, required=True, help="PR number")
    parser.add_argument("--repo-paths", required=True, help="OWNER/REPO:/absolute/path,...")
    parser.add_argument(
        "--read-token-from-stdin",
        action="store_true",
        help="read the GitHub token from the first line of stdin",
    )
    parser.add_argument("--base-ref", default=DEFAULT_BASE_REF)
    parser.add_argument(
        "--command",
        default=DEFAULT_DEVIN_COMMAND,
        help="Devin CLI command (default: devin)",
    )
    parser.add_argument("--model", default="", help="model override")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument("--max-diff-bytes", type=int, default=DEFAULT_MAX_DIFF_BYTES)
    parser.add_argument(
        "--max-diff-hard-limit-bytes",
        type=int,
        default=DEFAULT_MAX_DIFF_HARD_LIMIT_BYTES,
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--prompt-lenses",
        default=",".join(DEFAULT_PROMPT_LENSES),
    )
    parser.add_argument("--prompt-dir", type=Path, default=None)
    parser.add_argument(
        "--actions-run-id",
        default=os.environ.get("GITHUB_RUN_ID", ""),
        help="GitHub Actions run id for the audit-run trailer",
    )
    parser.add_argument(
        "--calibration-badge",
        default="",
        help="optional human-facing calibration badge text",
    )
    args = parser.parse_args(argv)

    token = resolve_github_token_from_stdin_or_env(args.read_token_from_stdin)
    if not token:
        print(
            "error: set GITHUB_TOKEN or pass --read-token-from-stdin",
            file=sys.stderr,
        )
        return 1

    repo_paths = parse_repo_paths(args.repo_paths)
    prompt_lenses = code_mower_prompts.split_lenses(args.prompt_lenses)

    config = AuditConfig(
        github_token=token,
        repo=args.repo,
        pr_number=args.pr,
        repo_paths=repo_paths,
        command=args.command,
        model=args.model,
        base_ref=args.base_ref,
        timeout=args.timeout,
        max_diff_bytes=args.max_diff_bytes,
        max_diff_hard_limit_bytes=args.max_diff_hard_limit_bytes,
        dry_run=args.dry_run,
        prompt_lenses=prompt_lenses,
        prompt_dir=args.prompt_dir,
        actions_run_id=args.actions_run_id or None,
        calibration_badge=args.calibration_badge,
    )

    try:
        result = audit_pr(config)
        if args.dry_run:
            print(result.comment_body)
        return audit_exit_code(result.verdict)
    except (
        OSError,
        RuntimeError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        urllib.error.URLError,
        ValueError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
