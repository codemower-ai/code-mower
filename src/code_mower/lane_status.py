#!/usr/bin/env python3
"""Concise lane visibility for Code Mower operators."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlparse

from . import config as code_mower_config
from . import session_lease, tracker_queue


LANE_STATUS_SCHEMA = "code_mower.laneStatus.v1"
WORKFLOW_TERMS = ("code mower", "code-mower", "gate", "audit", "dispatch", "labeler", "clear-stale")
CHECK_TERMS = ("code-mower", "gate", "package", "audit", "label", "dispatch", "gitar", "clear-stale")
GATE_RERUN_ACTIONS = {
    "fix failing check",
    "rerun stale gate",
    "waiting for audits or owner input",
    "waiting for checks",
    "ready for merge or auto-merge",
}
PENDING_STATES = {"", "pending", "queued", "in_progress", "requested"}
PROCESS_PROVIDERS = {
    "antigravity": "antigravity",
    "claude": "claude",
    "codex": "codex",
    "cursor": "cursor",
    "devin": "devin",
    "gemini": "gemini",
    "gitar": "gitar",
    "muse": "muse",
}
BOARD_DEFAULT_PORTS = set(range(5332, 5342))
LOCAL_BOARD_DEFAULT_PORTS = BOARD_DEFAULT_PORTS
LOCAL_BOARD_PROCESS_NAMES = {"code-mower", "python", "python3"}
LOCAL_PATH_REDACTION = "[local path hidden]"


class LaneStatusUnavailable(RuntimeError):
    """Raised when an optional lane-status input cannot be read safely."""


GitHubJsonRunner = Callable[[Sequence[str]], Any]
CommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]
BoardInventoryCollector = Callable[..., dict[str, Any]]


def _text(value: Any) -> str:
    return str(value or "").strip()


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _run_gh_json(args: Sequence[str], *, timeout: float = 20.0) -> Any:
    try:
        completed = subprocess.run(
            ["gh", *args],
            check=False,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise LaneStatusUnavailable(f"gh {args[0] if args else 'command'} timed out") from exc
    if completed.returncode != 0:
        raise LaneStatusUnavailable(f"gh {args[0] if args else 'command'} failed")
    try:
        return json.loads(completed.stdout or "null")
    except json.JSONDecodeError as exc:
        raise LaneStatusUnavailable("gh returned non-JSON output") from exc


def _run_command(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(args), check=False, text=True, capture_output=True, timeout=3)


def run_gh_json(args: Sequence[str], *, timeout: float = 20.0) -> Any:
    return _run_gh_json(args, timeout=timeout)


def run_command(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return _run_command(args)


def _stdout(command_runner: CommandRunner, args: Sequence[str]) -> str:
    return _probe(command_runner, args).stdout


# Which nonzero exits count as an answer is each tool's own convention, so the
# set travels with the call rather than being global. `lsof` says "nothing
# matched" by exiting 1, and so do `git config --get` and `ps -p`; `ss` has no
# such code, reporting an empty table by exiting 0 and reserving every nonzero
# exit for a failure. A tool that raises, times out, or exits outside its own
# answered set did not answer at all, and the two have to stay distinguishable
# -- conflating them is how "the port is free" gets inferred from "we could not
# look".
_ANSWERED_RETURNCODES = (0, 1)
_LSOF_ANSWERED_RETURNCODES = (0, 1)
_SS_ANSWERED_RETURNCODES = (0,)


class ProbeResult(NamedTuple):
    """What a probe answered, and anything it said about why it could not."""

    answered: bool
    stdout: str
    diagnostic: str


def _probe(
    command_runner: CommandRunner,
    args: Sequence[str],
    *,
    answered_returncodes: Sequence[int] = _ANSWERED_RETURNCODES,
) -> ProbeResult:
    """Run a command, reporting whether it answered as well as what it said."""

    try:
        completed = command_runner(args)
    except (OSError, subprocess.TimeoutExpired):
        return ProbeResult(False, "", "")
    stdout = completed.stdout or ""
    if completed.returncode == 0:
        return ProbeResult(True, stdout, completed.stderr or "")
    # An exit inside the tool's answered set still carries whatever the tool
    # printed: an exit code alone cannot separate "nothing matched" from "here
    # is why I could not look", so the diagnostic travels with the answer and
    # the caller that acts on emptiness gets to read it.
    return ProbeResult(
        completed.returncode in answered_returncodes,
        "",
        f"{completed.stderr or ''}{stdout}",
    )


# `lsof` warns on stderr about filesystems it could not stat while still
# answering completely about TCP listeners, and it emits those warnings with the
# same exit 1 it uses for "nothing matched". A warning is a caveat; anything
# else it says is a reason the inventory cannot be trusted.
_WARNING_LINE = re.compile(r"^(?:[\w./-]+:\s*)?warning\b", re.IGNORECASE)


def _diagnostic_is_error(diagnostic: str) -> bool:
    """Whether a probe's output describes a failure rather than a caveat."""

    return any(
        line.strip() and not _WARNING_LINE.match(line.strip())
        for line in diagnostic.splitlines()
    )


def _label_groups(pr: Mapping[str, Any]) -> dict[str, list[str]]:
    labels = pr.get("labels") if isinstance(pr.get("labels"), list) else []
    names = sorted(
        _text(label.get("name"))
        for label in labels
        if isinstance(label, Mapping) and _text(label.get("name"))
    )
    return {
        "builder": [name for name in names if name.startswith("builder:")],
        "dispatched": [name for name in names if "dispatch" in name],
        "needs": [name for name in names if name.startswith("needs-")],
        "done": [name for name in names if name.endswith("-done")],
        "blocked": [name for name in names if name.endswith("-blocked") or "blocked" in name],
    }


def _check_value(check: Mapping[str, Any], keys: Sequence[str], default: str) -> str:
    for key in keys:
        value = _text(check.get(key))
        if value:
            return value
    return default


def _check_identity(check: Mapping[str, Any]) -> tuple[str, str, str, str]:
    app = check.get("app")
    app_name = ""
    if isinstance(app, Mapping):
        app_name = _check_value(app, ("slug", "name", "databaseId"), "")
    provider_url = _check_value(check, ("detailsUrl", "targetUrl"), "")
    try:
        provider_host = urlparse(provider_url).hostname or ""
    except ValueError:
        provider_host = ""
    return (
        _text(check.get("__typename")).casefold(),
        _check_value(check, ("name", "context", "workflowName"), "unknown").casefold(),
        _text(check.get("workflowName")).casefold(),
        (app_name or provider_host).casefold(),
    )


def _check_timestamp(check: Mapping[str, Any]) -> str:
    return _check_value(check, ("startedAt", "createdAt", "completedAt"), "")


def _checks(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    current: dict[tuple[str, str, str, str], tuple[str, int, Mapping[str, Any]]] = {}
    order: list[tuple[str, str, str, str]] = []
    for index, check in enumerate(raw):
        if not isinstance(check, Mapping):
            continue
        identity = _check_identity(check)
        candidate = (_check_timestamp(check), index, check)
        if identity not in current:
            order.append(identity)
        if identity not in current or candidate[:2] >= current[identity][:2]:
            current[identity] = candidate
    checks = [
        {
            "name": _check_value(check, ("name", "context", "workflowName"), "unknown"),
            "state": _check_value(check, ("conclusion", "state", "status"), "unknown").lower(),
        }
        for _timestamp, _index, check in (current[identity] for identity in order)
    ]
    major = [check for check in checks if any(term in check["name"].lower() for term in CHECK_TERMS)]
    return (major or checks)[:8]


def _has_code_mower_check_claim(raw: Any) -> bool:
    """Inspect every readable raw check identity for Code Mower provenance.

    The operator-facing check projection is intentionally bounded.  Provenance
    classification must not inherit that display limit, because a real Code
    Mower check can appear after any number of unrelated checks.
    """
    if not isinstance(raw, list):
        return False
    for check in raw:
        if not isinstance(check, Mapping):
            continue
        for field in ("name", "context", "workflowName"):
            value = check.get(field)
            if not isinstance(value, str):
                continue
            if _is_code_mower_check_identity(value):
                return True
        app = check.get("app")
        if isinstance(app, Mapping):
            for field in ("slug", "name"):
                value = app.get(field)
                if not isinstance(value, str):
                    continue
                if _normalized_app_identity(value) == "code-mower":
                    return True
    return False


def _is_code_mower_check_identity(value: str) -> bool:
    """Match the normalized Code Mower check namespace at an exact boundary."""

    normalized = re.sub(r"\s+", " ", value.strip().casefold()).replace("_", "-")
    if normalized.startswith("code mower"):
        normalized = "code-mower" + normalized.removeprefix("code mower")
    return (
        normalized == "code-mower"
        or normalized.startswith("code-mower/")
        or normalized.startswith("code-mower ")
    )


def _normalized_app_identity(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.strip().casefold()).strip("-")


def _status_check_rollup_is_readable(raw: Any) -> bool:
    """Validate the GitHub union records used as check identities.

    `gh pr --json statusCheckRollup` returns CheckRun and StatusContext union
    variants.  Tests and older gh versions may omit ``__typename``, so the
    primary ``name``/``context`` field also identifies the variant.  Optional
    fields may be absent or null, but a present value must retain its source
    type; stringifying malformed identity data would make an incomplete list
    look like trustworthy evidence that no Code Mower check exists.
    """
    if not isinstance(raw, list):
        return False
    for check in raw:
        if not isinstance(check, Mapping):
            return False

        typename = check.get("__typename")
        if typename is not None and typename not in {"CheckRun", "StatusContext"}:
            return False

        for field in ("name", "context", "workflowName"):
            if field in check and check[field] is not None and not isinstance(check[field], str):
                return False

        name = check.get("name")
        context = check.get("context")
        has_name = isinstance(name, str) and bool(name.strip())
        has_context = isinstance(context, str) and bool(context.strip())
        if typename == "CheckRun" and (not has_name or has_context):
            return False
        if typename == "StatusContext" and (not has_context or has_name):
            return False
        if typename is None and has_name == has_context:
            return False
        variant = typename or ("CheckRun" if has_name else "StatusContext")

        # Reject known fields from the other side of the GraphQL union.  Empty
        # nullable compatibility values carry no identity, but two populated
        # variant shapes must never be guessed into one.
        cross_variant_fields = (
            ("context", "targetUrl", "state")
            if variant == "CheckRun"
            else ("name", "workflowName", "detailsUrl", "conclusion", "status", "completedAt")
        )
        if any(check.get(field) not in (None, "") for field in cross_variant_fields):
            return False

        for field in (
            "detailsUrl", "targetUrl", "startedAt", "createdAt", "completedAt",
            "conclusion", "state", "status",
        ):
            if field in check and check[field] is not None and not isinstance(check[field], str):
                return False

        app = check.get("app")
        if app is not None:
            if variant != "CheckRun":
                return False
            if not isinstance(app, Mapping):
                return False
            recognized_identity = False
            normalized_text_identities = []
            for field in ("slug", "name"):
                if field in app:
                    if not isinstance(app[field], str) or not app[field].strip():
                        return False
                    normalized_identity = _normalized_app_identity(app[field])
                    if not normalized_identity:
                        return False
                    normalized_text_identities.append(normalized_identity)
                    recognized_identity = True
            if len(set(normalized_text_identities)) > 1:
                return False
            if "databaseId" in app:
                database_id = app["databaseId"]
                if not (
                    (isinstance(database_id, str) and bool(database_id.strip()))
                    or (type(database_id) is int and database_id > 0)
                ):
                    return False
                recognized_identity = True
            if not recognized_identity:
                return False
    return True


def _has_state(checks: Sequence[Mapping[str, str]], states: set[str]) -> bool:
    return any(check.get("state", "") in states for check in checks)


def _audit_need_lanes(labels: Mapping[str, Sequence[str]]) -> tuple[str, ...]:
    lanes = []
    for label in labels.get("needs", ()):
        if label.startswith("needs-") and label.endswith("-audit"):
            lanes.append(label.removeprefix("needs-").removesuffix("-audit"))
    return tuple(lanes)


def _has_pending_gate(checks: Sequence[Mapping[str, str]]) -> bool:
    return any("gate" in check.get("name", "").lower() and check.get("state", "") in PENDING_STATES for check in checks)


def _stale_next_action_and_detail(
    labels: Mapping[str, Sequence[str]],
    checks: Sequence[Mapping[str, str]],
    stale: bool,
    next_action: str,
) -> tuple[str, str]:
    if not stale or labels.get("blocked"):
        return next_action, ""
    audit_lanes = _audit_need_lanes(labels)
    if audit_lanes:
        lane_text = ", ".join(audit_lanes)
        return (
            "requeue stale audit",
            f"stale audit request for {lane_text}; check the audit runner/dispatcher and requeue the lane",
        )
    if _has_pending_gate(checks):
        return "rerun stale gate", "stale gate status; rerun the gate workflow for the current head"
    return next_action, "stale pending evidence; inspect recent workflows and requeue the stuck lane"


def _next_action(
    labels: Mapping[str, Sequence[str]],
    checks: Sequence[Mapping[str, str]],
    merge_state: str,
    is_draft: bool,
) -> str:
    if labels.get("blocked"):
        return "fix BLOCKED audit"
    if is_draft:
        return "finish draft PR"
    if _has_state(checks, {"failure", "failed", "error", "timed_out", "cancelled"}):
        return "fix failing check"
    if merge_state in {"BEHIND", "DIRTY"}:
        return "rebase/behind"
    if labels.get("needs"):
        return "waiting for audits or owner input"
    if _has_state(checks, PENDING_STATES):
        return "waiting for checks"
    if merge_state == "CLEAN" and labels.get("done"):
        return "ready for merge or auto-merge"
    return "inspect PR"


def _matching_checkout(checkout: str | Path | None, repo: str) -> Path | None:
    from .init import _detect_github_repo_slug
    slug = _detect_github_repo_slug(Path(checkout)) if checkout is not None and repo else ""
    if not slug or slug.lower() != repo.strip().lower():
        return None
    try:
        top = subprocess.run(["git", "-C", str(checkout), "rev-parse", "--show-toplevel"], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        return Path(top.stdout.strip()) if top.returncode == 0 and top.stdout.strip() else Path(checkout)
    except OSError:
        return Path(checkout)


_REUSABLE_GATE_WORKFLOW = "codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml"


def _gate_workflow_info(workflow_text: str, *, allow_standard: bool = True) -> tuple[bool, bool]:
    try:
        import yaml
        parsed = yaml.safe_load(workflow_text)
    except Exception:
        return False, False
    jobs = parsed.get("jobs") if isinstance(parsed, Mapping) else None
    thin_job = next((j for j in jobs.values() if isinstance(j, Mapping) and isinstance(j.get("uses"), str) and j["uses"].strip().startswith(f"{_REUSABLE_GATE_WORKFLOW}@")), None) if isinstance(jobs, Mapping) else None
    recognized = thin_job is not None or (allow_standard and ("code-mower/gate" in workflow_text or "CODE_MOWER_GATE_LANES_JSON" in workflow_text))
    on_block = (parsed.get("on") if "on" in parsed else parsed.get(True)) if isinstance(parsed, Mapping) else None
    inputs = (on_block.get("workflow_dispatch") or {}).get("inputs") if isinstance(on_block, Mapping) and isinstance(on_block.get("workflow_dispatch"), Mapping) else None
    forwards = thin_job is None or (isinstance(w := thin_job.get("with"), Mapping) and isinstance(w.get("pr_number"), str) and "inputs.pr_number" in w["pr_number"] and isinstance(w.get("head_sha"), str) and "inputs.head_sha" in w["head_sha"])
    return recognized, isinstance(inputs, Mapping) and "pr_number" in inputs and "head_sha" in inputs and forwards


def _installed_gate_workflow_filename(repo_root: str | Path | None = None) -> str:
    from .agent_rules import GATE_WORKFLOW_RELPATH, GATE_WORKFLOW_RELPATHS, THIN_WORKFLOW_RELPATHS
    if repo_root is not None:
        root = Path(repo_root)
        for rel, allow_std in (*((r, True) for r in GATE_WORKFLOW_RELPATHS), *((r, False) for r in THIN_WORKFLOW_RELPATHS)):
            p = root / rel
            try:
                if not p.is_symlink() and p.is_file() and all(_gate_workflow_info(p.read_text(encoding="utf-8"), allow_standard=allow_std)):
                    return p.name
            except (OSError, UnicodeDecodeError):
                continue
    return Path(GATE_WORKFLOW_RELPATH).name


def _remote_gate_workflow_filename(repo: str, gh_json_runner: GitHubJsonRunner) -> tuple[str | None, set[str]]:
    import base64
    from .agent_rules import GATE_WORKFLOW_RELPATHS, THIN_WORKFLOW_RELPATHS
    try:
        payload = gh_json_runner(["workflow", "list", "--repo", repo, "--all", "--json", "path,name,state"])
    except LaneStatusUnavailable:
        return None, set()
    items = payload.get("workflows") if isinstance(payload, Mapping) else payload
    if not isinstance(items, list):
        return None, set()
    by_path = {_text(w.get("path")): str(w.get("state") or "active").lower() for w in items if isinstance(w, Mapping)}
    maybe_truncated, lookup_failed, blocked = len(items) >= 50, False, set()
    if maybe_truncated:
        try:
            paged = gh_json_runner(["api", "--paginate", "--slurp", f"repos/{repo}/actions/workflows?per_page=100"])
            pages = paged if isinstance(paged, list) else [paged]
            wf_pages = [p.get("workflows") for p in pages if isinstance(p, Mapping) and isinstance(p.get("workflows"), list)]
            if wf_pages:
                for page_items in wf_pages:
                    for w in page_items:
                        if isinstance(w, Mapping) and _text(w.get("path")):
                            by_path[_text(w.get("path"))] = str(w.get("state") or "active").lower()
                maybe_truncated = False
        except LaneStatusUnavailable:
            pass
    for rel, allow_std in (*((r, True) for r in GATE_WORKFLOW_RELPATHS), *((r, False) for r in THIN_WORKFLOW_RELPATHS)):
        state = by_path.get(rel)
        if state is None and maybe_truncated:
            try:
                meta = gh_json_runner(["api", f"repos/{repo}/actions/workflows/{Path(rel).name}"])
                if not isinstance(meta, Mapping):
                    lookup_failed = True
                    continue
                state = str(meta.get("state") or "active").lower() if _text(meta.get("path")) == rel else None
            except LaneStatusUnavailable:
                lookup_failed = True
                continue
        if state is None:
            if not maybe_truncated:
                blocked.add(Path(rel).name)
            continue
        if state != "active":
            blocked.add(Path(rel).name)
        try:
            blob = gh_json_runner(["api", f"repos/{repo}/contents/{rel}"])
            raw = blob.get("content") if isinstance(blob, Mapping) else None
            if not isinstance(blob, Mapping) or not isinstance(raw, str):
                lookup_failed = True
                continue
            text = base64.b64decode(raw).decode("utf-8") if blob.get("encoding") == "base64" else raw
        except (LaneStatusUnavailable, ValueError, UnicodeDecodeError):
            lookup_failed = True
            continue
        recognized, dispatchable = _gate_workflow_info(text, allow_standard=allow_std) if text else (False, False)
        if recognized and dispatchable and state == "active":
            return Path(rel).name, blocked
        blocked.add(Path(rel).name)
    return (None if lookup_failed else ""), blocked
def _gate_rerun_command(repo: str, number: int, head_sha: str, *, repo_root: str | Path | None = None, workflow_name: str | None = None) -> str:
    if not repo or not number or not head_sha or workflow_name == "":
        return ""
    if workflow_name is None:
        workflow_name = _installed_gate_workflow_filename(_matching_checkout(repo_root, repo))
    return f"gh workflow run {workflow_name} --repo {repo} -f pr_number={number} -f head_sha={head_sha}"


def _stale(
    updated_at: str,
    now: datetime,
    minutes: int,
    labels: Mapping[str, Any],
    checks: Sequence[Mapping[str, str]],
) -> bool:
    if not (labels.get("needs") or _has_state(checks, PENDING_STATES)):
        return False
    try:
        updated = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    return updated < now - timedelta(minutes=minutes)


def _author(pr: Mapping[str, Any]) -> str:
    author = pr.get("author")
    return _text(author.get("login")) if isinstance(author, Mapping) else _text(author)


def _extract_code_mower_labels(lineage_config: Mapping[str, Any] | None) -> set[str]:
    """Extract all configured Code Mower labels from policy.

    Returns builder labels, dispatch labels, and audit labels derived from
    validated policy. Empty when lineage_config is None or lanes are missing.
    """
    if lineage_config is None:
        return set()

    labels = set()

    builder_identity = lineage_config.get("builder_identity", {})
    if isinstance(builder_identity, Mapping):
        builder_labels = builder_identity.get("labels", {})
        if isinstance(builder_labels, Mapping):
            labels.update(_text(label).lower() for label in builder_labels.keys())

            for label, lane in builder_labels.items():
                label_lower = _text(label).lower()
                if label_lower.startswith("builder:"):
                    label_suffix = label_lower.removeprefix("builder:")
                    if label_suffix:
                        labels.add(f"dispatched:{label_suffix}")
                    lane_lower = _text(lane).lower()
                    labels.add(f"dispatched:{lane_lower}")

    lanes = lineage_config.get("lanes", {})
    if isinstance(lanes, Mapping):
        for lane_data in lanes.values():
            if not isinstance(lane_data, Mapping):
                continue

            lane_labels = lane_data.get("labels", {})
            if isinstance(lane_labels, Mapping):
                for label_type in ("needs", "done", "blocked"):
                    label = lane_labels.get(label_type, "")
                    if label:
                        labels.add(_text(label).lower())

    return labels


def _has_code_mower_claim(
    *,
    labels: Sequence[str],
    author: str,
    branch: str,
    has_code_mower_check: bool,
    identity: Any,
    has_lineage_markers: bool,
    lineage_config: Mapping[str, Any] | None = None,
) -> bool:
    """Check if a PR has any Code Mower provenance claim.

    Returns True if the PR has configured builder/dispatch/audit labels, a mapped
    author, a configured branch prefix, Code Mower checks, or readable lineage
    markers. Returns False for ordinary PRs with no Code Mower involvement.
    """
    if has_lineage_markers:
        return True

    label_set = set(_text(label).lower() for label in labels)

    configured_labels = _extract_code_mower_labels(lineage_config)
    if label_set & configured_labels:
        return True

    if has_code_mower_check:
        return True

    if identity:
        identity_authors = getattr(identity, "authors", ())
        if identity_authors:
            author_lower = _text(author).lower()
            configured_authors = {_text(account).lower() for account, _ in identity_authors}
            if author_lower in configured_authors:
                return True

        identity_prefixes = getattr(identity, "branch_prefixes", ())
        if identity_prefixes:
            branch_lower = _text(branch).lower()
            if any(branch_lower.startswith(_text(prefix).lower()) for prefix, _ in identity_prefixes):
                return True

    return False


def _summarize_pr(
    repo: str,
    pr: Mapping[str, Any],
    now: datetime,
    stale_minutes: int,
    *,
    repo_root: str | Path | None = None,
    gate_workflow: str | None = None,
) -> dict[str, Any]:
    labels = _label_groups(pr)
    checks = _checks(pr.get("statusCheckRollup"))
    merge_state = _text(pr.get("mergeStateStatus")) or "UNKNOWN"
    updated_at = _text(pr.get("updatedAt"))
    is_draft = bool(pr.get("isDraft"))
    number = pr.get("number") if type(pr.get("number")) is int and pr["number"] > 0 else 0
    head_sha = _text(pr.get("headRefOid"))
    next_action = _next_action(labels, checks, merge_state, is_draft)
    stale = _stale(updated_at, now, stale_minutes, labels, checks)
    next_action, next_detail = _stale_next_action_and_detail(labels, checks, stale, next_action)
    return {
        "number": number,
        "title": _text(pr.get("title")),
        "url": _text(pr.get("url")),
        "branch": _text(pr.get("headRefName")),
        "head_sha": head_sha,
        "author": _author(pr),
        "is_draft": is_draft,
        "merge_state": merge_state,
        "updated_at": updated_at,
        "labels": labels,
        "checks": checks,
        "stale": stale,
        "next_action": next_action,
        "next_detail": next_detail,
        "gate_rerun_command": _gate_rerun_command(repo, number, head_sha, repo_root=repo_root, workflow_name=gate_workflow),
    }


def _summarize_run(run: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": run.get("databaseId"),
        "workflow": _text(run.get("workflowName") or run.get("name")),
        "title": _text(run.get("displayTitle")),
        "status": _text(run.get("status")),
        "conclusion": _text(run.get("conclusion")),
        "event": _text(run.get("event")),
        "branch": _text(run.get("headBranch")),
        "created_at": _text(run.get("createdAt")),
        "updated_at": _text(run.get("updatedAt")),
        "url": _text(run.get("url")),
    }


def _is_relevant_run(run: Mapping[str, Any]) -> bool:
    fields = ("name", "workflowName", "displayTitle", "headBranch")
    haystack = " ".join(_text(run.get(key)) for key in fields).lower()
    return any(term in haystack for term in WORKFLOW_TERMS)


def _gate_alerts(prs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    alerts = []
    for pr in prs:
        if pr["labels"]["blocked"]:
            alerts.append({"pr_number": pr["number"], "kind": "blocked-audit", "message": f"PR #{pr['number']} has a blocked audit label"})
        if pr["stale"]:
            alerts.append({"pr_number": pr["number"], "kind": "stale-gate", "message": f"PR #{pr['number']} has stale pending audit/gate evidence"})
        if any("gate" in check["name"].lower() and check["state"] in {"failure", "failed", "error"} for check in pr["checks"]):
            alerts.append({"pr_number": pr["number"], "kind": "gate-failed", "message": f"PR #{pr['number']} has failing gate status"})
    return alerts


def _remote(
    repo: str,
    gh_json_runner: GitHubJsonRunner,
    now: datetime,
    pr_limit: int,
    workflow_limit: int,
    stale_minutes: int,
    lineage_config: Mapping[str, Any] | None = None,
    *,
    checkout: str | Path | None = None,
) -> dict[str, Any]:
    errors: list[str] = []
    try:
        raw_prs = gh_json_runner([
            "pr", "list", "--repo", repo, "--state", "open", "--limit", str(pr_limit),
            "--json", "number,title,url,headRefName,headRefOid,author,isDraft,mergeStateStatus,updatedAt,labels,statusCheckRollup",
        ])
    except LaneStatusUnavailable as exc:
        raw_prs = []
        errors.append(f"pull_requests: {exc}")
    raw_prs = raw_prs if isinstance(raw_prs, list) else []
    gate_wf: str | None = None
    if raw_prs:
        remote_wf, disabled_wfs = _remote_gate_workflow_filename(repo, gh_json_runner)
        local_wf = _installed_gate_workflow_filename(_matching_checkout(checkout, repo)) if remote_wf is None else remote_wf
        gate_wf = "" if remote_wf is None and local_wf in disabled_wfs else local_wf
    prs = [
        _summarize_pr(repo, pr, now, stale_minutes, repo_root=checkout, gate_workflow=gate_wf)
        for pr in raw_prs
        if isinstance(pr, Mapping)
    ]

    from .audit_labeler_lib import (
        lineage_authorities,
        lineage_commit_messages,
        lineage_decision,
        lineage_history,
        lineage_identity,
        lineage_projection,
    )
    from .builder_lineage import Target, ContractError, admit, lineage_control_comments
    from . import config as policy_config
    budget = 64  # Global history requests, including terminal probes; every listed PR stays visible.
    commit_budget = 64  # Separate bounded commit-history budget so trailer checks do not starve comment history.
    for pr, raw_pr in zip(prs, (item for item in raw_prs if isinstance(item, Mapping)), strict=True):
        if lineage_config is None:
            pr["lineage"] = {
                "status": "optional",
                "reason": "lineage_policy_not_configured",
                "current_writer": None,
                "contributors": [],
                "admitted_reviewers": [],
                "next_action": "pass --config code-mower.yml to evaluate lineage",
            }
            continue
        identity = None
        has_lineage_markers = False
        prerequisites_validated = False
        history_validated = False
        commits_validated = False
        raw_labels = raw_pr.get("labels")
        label_names = [item.get("name", "") for item in raw_labels if isinstance(item, Mapping)] if isinstance(raw_labels, list) else []
        raw_author = raw_pr.get("author")
        author_login = raw_author.get("login", "") if isinstance(raw_author, Mapping) else ""
        raw_branch = raw_pr.get("headRefName")
        branch = raw_branch if isinstance(raw_branch, str) else ""
        raw_checks = raw_pr.get("statusCheckRollup")
        checks_readable = _status_check_rollup_is_readable(raw_checks)
        has_code_mower_check = checks_readable and _has_code_mower_check_claim(raw_checks)

        try:
            if policy_config.validate_config(lineage_config):
                raise ContractError("Trusted validated status policy required")
            identity = lineage_identity(lineage_config)
            authority = lineage_authorities(lineage_config)
            if (not isinstance(raw_labels, list)
                    or any(not isinstance(item, Mapping)
                           or not isinstance(item.get("name"), str)
                           or not item["name"].strip() for item in raw_labels)
                    or not isinstance(raw_author, Mapping)
                    or not isinstance(raw_author.get("login"), str)
                    or not raw_author["login"].strip()
                    or not isinstance(raw_branch, str)
                    or not checks_readable):
                raise ContractError("Exact readable labels, author, branch, and checks required")
            target = Target(repo, raw_pr.get("number"), raw_branch, raw_pr.get("headRefOid"))
            prerequisites_validated = True
            def page(number, size, target=target):
                nonlocal budget
                if budget <= 0:
                    raise ContractError("Global lineage retrieval budget exhausted")
                budget -= 1
                return gh_json_runner(["api", f"repos/{target.repo}/issues/{target.pr_number}/comments?per_page={size}&page={number}"])
            history = lineage_history(page)
            history_validated = True

            for comment in history.comments:
                if (comment.account in authority.accounts
                        and lineage_control_comments(comment.body)):
                    has_lineage_markers = True
                    break

            if identity.enabled:
                def commit_page(number, size, target=target):
                    nonlocal commit_budget
                    if commit_budget <= 0:
                        raise ContractError("Global lineage commit retrieval budget exhausted")
                    commit_budget -= 1
                    return gh_json_runner(["api", f"repos/{target.repo}/pulls/{target.pr_number}/commits?per_page={size}&page={number}"])
                commit_messages = lineage_commit_messages(commit_page, expected_head_sha=target.head_sha)
            else:
                commit_messages = ()

            chain, decision = lineage_decision(target, identity, authority, history,
                author=author_login, labels=label_names, commit_messages=commit_messages)
            commits_validated = True
            pr["lineage"] = lineage_projection(decision)
            pr["lineage"]["repo"] = target.repo
            pr["lineage"]["pr_number"] = target.pr_number
            pr["lineage"]["branch"] = target.branch
            lanes = lineage_config.get("lanes", {})
            pr["lineage"]["admitted_reviewers"] = sorted({
                str(lane.get("author_lane") or lane.get("trailer_lane") or lane.get("provider") or key)
                for key, lane in lanes.items() if isinstance(lane, Mapping)
                and admit(decision, str(lane.get("author_lane") or lane.get("trailer_lane") or lane.get("provider") or key))})
            if pr["lineage"]["status"] == "ready" and pr["lineage"]["reason"] == "no_identity" and not pr["lineage"]["contributors"]:
                has_claim = _has_code_mower_claim(
                    labels=label_names,
                    author=author_login,
                    branch=branch,
                    has_code_mower_check=has_code_mower_check,
                    identity=identity,
                    has_lineage_markers=has_lineage_markers,
                    lineage_config=lineage_config,
                )
                if not has_claim:
                    pr["lineage"] = {"status": "unmanaged", "reason": "no_code_mower_provenance",
                                     "current_writer": None, "contributors": [], "admitted_reviewers": []}
        except LaneStatusUnavailable:
            has_claim = _has_code_mower_claim(
                labels=label_names,
                author=author_login,
                branch=branch,
                has_code_mower_check=has_code_mower_check,
                identity=identity,
                has_lineage_markers=has_lineage_markers,
                lineage_config=lineage_config,
            )
            if has_claim:
                pr["lineage"] = {
                    "status": "unavailable",
                    "reason": "lineage_unreadable",
                    "current_writer": None,
                    "contributors": [],
                    "admitted_reviewers": [],
                    "next_action": "restore readable lineage metadata and rerun status",
                }
            elif identity is not None and identity.enabled and not commits_validated:
                pr["lineage"] = {"status": "unknown", "reason": "lineage_unreadable",
                                 "current_writer": None, "contributors": [], "admitted_reviewers": []}
            else:
                pr["lineage"] = {"status": "unmanaged", "reason": "no_code_mower_provenance",
                                 "current_writer": None, "contributors": [], "admitted_reviewers": []}
        except (ValueError, KeyError, TypeError, RuntimeError):
            if (not prerequisites_validated or not history_validated
                    or (identity is not None and identity.enabled and not commits_validated)):
                pr["lineage"] = {"status": "unknown", "reason": "lineage_unreadable",
                                 "current_writer": None, "contributors": [], "admitted_reviewers": []}
            else:
                has_claim = _has_code_mower_claim(
                    labels=label_names,
                    author=author_login,
                    branch=branch,
                    has_code_mower_check=has_code_mower_check,
                    identity=identity,
                    has_lineage_markers=has_lineage_markers,
                    lineage_config=lineage_config,
                )
                if has_claim:
                    pr["lineage"] = {"status": "unknown", "reason": "lineage_unreadable",
                                     "current_writer": None, "contributors": [], "admitted_reviewers": []}
                else:
                    pr["lineage"] = {"status": "unmanaged", "reason": "no_code_mower_provenance",
                                     "current_writer": None, "contributors": [], "admitted_reviewers": []}
        if pr["lineage"]["status"] == "unavailable":
            pr["next_action"] = str(pr["lineage"]["next_action"])
            pr["next_detail"] = "lineage unavailable: " + pr["lineage"]["reason"]
        elif pr["lineage"]["status"] == "unmanaged":
            pass
        elif pr["lineage"]["status"] != "ready":
            pr["next_action"] = "owner action required"
            pr["next_detail"] = "lineage " + pr["lineage"]["status"] + ": " + pr["lineage"]["reason"]

    try:
        raw_runs = gh_json_runner([
            "run", "list", "--repo", repo, "--limit", str(workflow_limit),
            "--json", "databaseId,name,workflowName,displayTitle,status,conclusion,event,headBranch,createdAt,updatedAt,url",
        ])
    except LaneStatusUnavailable as exc:
        raw_runs = []
        errors.append(f"workflow_runs: {exc}")
    raw_runs = raw_runs if isinstance(raw_runs, list) else []
    runs = [_summarize_run(run) for run in raw_runs if isinstance(run, Mapping) and _is_relevant_run(run)][:10]
    alerts = _gate_alerts(prs)
    return {"available": not errors, "errors": errors, "pull_requests": prs, "workflow_runs": runs, "gate_health": {"status": "warn" if alerts else "pass", "alerts": alerts}}


def _port(name: str) -> int | None:
    match = re.search(r":(\d+)(?:\s|$)", name)
    return int(match.group(1)) if match else None


def _endpoint_port(value: str) -> int | None:
    match = re.search(r":(\d+)$", value.strip())
    return int(match.group(1)) if match else None


def _endpoint_host(value: str) -> str:
    value = value.strip()
    if value.startswith("["):
        match = re.match(r"\[([^\]]+)\]:\d+$", value)
        return _text(match.group(1)) if match else ""
    if ":" not in value:
        return ""
    return _text(value.rsplit(":", 1)[0])


def _url_host(host: str) -> str:
    if host in {"", "*", "0.0.0.0", "::"}:
        return "127.0.0.1"
    return host


def _local_board_url(host: str, port: int) -> str:
    host = _url_host(host)
    display_host = f"[{host}]" if ":" in host else host
    return f"http://{display_host}:{port}/"


def _board_repo_from_command(command: str) -> str:
    try:
        parts = shlex.split(command)
    except ValueError:
        parts = command.split()
    for index, part in enumerate(parts):
        if part == "--repo" and index + 1 < len(parts):
            return _text(parts[index + 1])
        if part.startswith("--repo="):
            return _text(part.partition("=")[2])
    return ""


def _listeners(text: str) -> list[dict[str, Any]]:
    current: dict[str, Any] = {}
    found = []
    for line in text.splitlines():
        if not line:
            continue
        key, value = line[0], line[1:]
        if key == "p":
            current = {"pid": value}
        elif key == "c":
            current["process"] = value
        elif key == "n" and current.get("pid") and _port(value) is not None:
            port = _port(value)
            assert port is not None
            found.append(
                {
                    "pid": int(current["pid"]),
                    "process": _text(current.get("process")),
                    "host": _endpoint_host(value),
                    "port": port,
                }
            )
    return found


def _ss_listeners(text: str) -> list[dict[str, Any]]:
    found = []
    for line in text.splitlines():
        parts = line.split(None, 6)
        if not parts:
            continue
        listen_index = 0 if parts[0] == "LISTEN" else 1 if len(parts) > 1 and parts[1] == "LISTEN" else -1
        if listen_index < 0:
            continue
        local_index = listen_index + 3
        process_index = listen_index + 5
        if len(parts) <= process_index:
            continue
        port = _endpoint_port(parts[local_index])
        process_match = re.search(r'"([^"]+)",pid=(\d+)', parts[process_index])
        if port is None or not process_match:
            continue
        found.append(
            {
                "pid": int(process_match.group(2)),
                "process": _text(process_match.group(1)),
                "host": _endpoint_host(parts[local_index]),
                "port": port,
            }
        )
    return found


def _listener_inventory(command_runner: CommandRunner) -> tuple[bool, list[dict[str, Any]]]:
    """Every local TCP listener, paired with whether the host could be asked.

    An empty list means one of two opposite things -- nothing is listening, or
    neither `lsof` nor `ss` could be run -- and a caller deciding whether to
    mutate local state has to tell them apart. The flag carries that: `True`
    means a tool answered and this is the inventory, `False` means occupancy is
    unknown and no conclusion about the port may be drawn from the list.
    """

    answered, text = _listener_probe(
        command_runner,
        ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-FnPcn"],
        _LSOF_ANSWERED_RETURNCODES,
    )
    if text:
        return True, _listeners(text)
    fallback_answered, fallback_text = _listener_probe(
        command_runner,
        ["ss", "-H", "-ltnp"],
        _SS_ANSWERED_RETURNCODES,
    )
    if fallback_text:
        return True, _ss_listeners(fallback_text)
    return (answered or fallback_answered), []


def _listener_probe(
    command_runner: CommandRunner,
    args: Sequence[str],
    answered_returncodes: Sequence[int],
) -> tuple[bool, str]:
    """One listener probe, where an exit code alone does not settle the answer.

    A tool that exits inside its answered set but explains a failure while doing
    so has not taken the inventory. Reading that exit as a confirmed-empty one
    is what let "we could not look" be reported as "the port is free".

    The diagnostic only decides the *empty* case. A tool that listed listeners
    has answered whatever else it said on the way, so output is trusted first.
    """

    result = _probe(command_runner, args, answered_returncodes=answered_returncodes)
    if result.stdout:
        return True, result.stdout
    if _diagnostic_is_error(result.diagnostic):
        return False, ""
    return result.answered, ""


def local_listener_inventory(command_runner: CommandRunner = _run_command) -> dict[str, Any]:
    """`local_listeners`, with the availability of the answer kept alongside it."""

    available, listeners = _listener_inventory(command_runner)
    return {"available": available, "listeners": listeners}


def local_listeners(command_runner: CommandRunner = _run_command) -> list[dict[str, Any]]:
    """Every local TCP listener, unfiltered.

    `collect_local_boards` narrows this to Board-shaped listeners, which is the
    right inventory for "which Boards are running here" and the wrong one for
    "is this port free": a Node server on 5332 is not a Board, but it does hold
    the port, and an apply that treats the port as free would fight it.

    Returns the listeners alone. A caller that acts on emptiness -- "this port
    is free", "this port was released" -- must use `local_listener_inventory`
    instead, so an inventory that could not be taken is not read as an empty one.
    """

    return _listener_inventory(command_runner)[1]


def _process_cwd(pid: int, command_runner: CommandRunner) -> str:
    for line in _stdout(command_runner, ["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"]).splitlines():
        if line.startswith("n"):
            return line[1:].strip()
    pwdx = _stdout(command_runner, ["pwdx", str(pid)])
    match = re.match(rf"{pid}:\s*(.+)", pwdx.strip())
    if match:
        return match.group(1).strip()
    return ""


def _process_command(pid: int, command_runner: CommandRunner) -> str:
    return _stdout(command_runner, ["ps", "-p", str(pid), "-o", "command="]).strip()


CODE_MOWER_BOARD_COMMAND_TERMS = (
    "code-mower board",
    "code_mower.board",
    "code_mower.cli board",
)


def command_looks_like_code_mower_board(command: str) -> bool:
    lowered = command.lower()
    return any(term in lowered for term in CODE_MOWER_BOARD_COMMAND_TERMS)


def collect_local_boards(command_runner: CommandRunner = _run_command) -> dict[str, Any]:
    """Collect best-effort local listener hints without importing `code_mower.board`.

    Returns process/listener metadata only (`available`, `boards`, `message`);
    Board HTTP identity, version, managed-service, and restart-guidance fields
    are omitted because Board inventory enrichment is retired from `lane_status`.
    """
    available, listeners = _listener_inventory(command_runner)
    if not available:
        return {"available": False, "boards": [], "message": "local listener inventory unavailable"}
    if not listeners:
        return {"available": True, "boards": [], "message": "no local TCP listeners"}
    boards = []
    for listener in listeners:
        pid = int(listener["pid"])
        command = _process_command(pid, command_runner)
        cwd = _process_cwd(pid, command_runner)
        default_port = listener["port"] in LOCAL_BOARD_DEFAULT_PORTS
        process_name = str(listener["process"]).lower()
        board_like = command_looks_like_code_mower_board(command)
        runtime_like = process_name in LOCAL_BOARD_PROCESS_NAMES or process_name.startswith("python")
        if board_like or (default_port and runtime_like):
            confidence = "high" if board_like else "medium"
            host = _text(listener.get("host"))
            port = int(listener["port"])
            boards.append(
                {
                    **listener,
                    "cwd": cwd,
                    "confidence": confidence,
                    "repo": _board_repo_from_command(command),
                    "url": _local_board_url(host, port),
                }
            )
    return {"available": True, "boards": boards, "message": ""}


# --- Board startup grace ---------------------------------------------------
#
# A snapshot taken moments after `code-mower board serve` starts can observe the
# listener inventory before the Board has bound its port, and report "no Board
# is running" just before `board list` succeeds. `observe_local_boards` re-runs
# the same read-only observation for that one case, for a short bounded budget.
#
# The grace can only ever report what a later poll actually returned:
#
# - a Board that is already visible is reported immediately, with no delay, so a
#   stopped, wrong-repository, stale-version, or unhealthy Board is never hidden
#   or softened by waiting;
# - an unavailable listener inventory (no `lsof`/`ss`) is a tooling gap rather
#   than a startup race, so it is reported immediately too;
# - nothing is ever synthesized: the final observation is the reported one.
#
# Waiting is opt-in: `observe_local_boards` with no `grace` observes exactly
# once, like `collect_local_boards`. The caller that took a snapshot the user is
# reading -- `code-mower doctor` -- passes a `StartupGrace`, so no library
# caller starts waiting on a Board it never asked about.

BOARD_STARTUP_GRACE_SECONDS = 2.0
BOARD_STARTUP_POLL_INTERVAL_SECONDS = 0.25
BOARD_STARTUP_MAX_GRACE_SECONDS = 10.0
BOARD_STARTUP_GRACE_ENV = "CODE_MOWER_BOARD_STARTUP_GRACE_SECONDS"

BOARD_GRACE_VISIBLE_IMMEDIATELY = "board_visible_on_first_observation"
BOARD_GRACE_INVENTORY_UNAVAILABLE = "listener_inventory_unavailable"
BOARD_GRACE_DISABLED = "startup_grace_disabled"
BOARD_GRACE_VISIBLE_AFTER_GRACE = "board_visible_after_startup_grace"
BOARD_GRACE_NOT_VISIBLE_AFTER_GRACE = "board_not_visible_after_startup_grace"


@dataclass(frozen=True)
class StartupGrace:
    """Deterministically injectable timing for the Board startup grace."""

    budget_seconds: float | None = None
    poll_interval_seconds: float = BOARD_STARTUP_POLL_INTERVAL_SECONDS
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic


@dataclass(frozen=True)
class BoardObservation:
    """The final local-Board observation, plus how it was reached."""

    payload: Mapping[str, Any]
    grace: dict[str, Any]

    @property
    def boards(self) -> list[Any]:
        raw = self.payload.get("boards") if isinstance(self.payload, Mapping) else []
        return list(raw) if isinstance(raw, list) else []

    @property
    def available(self) -> bool:
        if not isinstance(self.payload, Mapping):
            return False
        return bool(self.payload.get("available", False))

    @property
    def visible(self) -> bool:
        return bool(self.boards)


def resolve_board_grace_seconds(
    requested: float | None,
    *,
    env: Mapping[str, str] | None = None,
) -> float:
    """Resolve the grace budget from an explicit value, the environment, or the default.

    An unparseable, non-finite, or negative environment value falls back to the
    default rather than disabling or unbounding the grace, and every result is
    clamped to `BOARD_STARTUP_MAX_GRACE_SECONDS` so no caller can turn a doctor
    snapshot into a long poll. Non-finite values are rejected before the clamp
    because `nan` compares false against everything, so `min()` would carry it
    straight through and leave the remaining budget never spent.
    """

    current_env = os.environ if env is None else env
    if requested is not None:
        candidate = float(requested)
    else:
        raw = current_env.get(BOARD_STARTUP_GRACE_ENV)
        if raw is None or str(raw).strip() == "":
            candidate = BOARD_STARTUP_GRACE_SECONDS
        else:
            try:
                candidate = float(str(raw).strip())
            except ValueError:
                candidate = BOARD_STARTUP_GRACE_SECONDS
    if not math.isfinite(candidate) or candidate < 0:
        candidate = BOARD_STARTUP_GRACE_SECONDS
    return min(candidate, BOARD_STARTUP_MAX_GRACE_SECONDS)


def _board_grace_detail(
    *,
    applied: bool,
    reason: str,
    attempts: int,
    budget_seconds: float,
    waited_seconds: float,
    poll_interval_seconds: float,
) -> dict[str, Any]:
    return {
        "applied": applied,
        "reason": reason,
        "attempts": attempts,
        "budget_seconds": round(float(budget_seconds), 3),
        "waited_seconds": round(float(waited_seconds), 3),
        "poll_interval_seconds": round(float(poll_interval_seconds), 3),
    }


def observe_local_boards(
    command_runner: CommandRunner | None = None,
    *,
    grace: StartupGrace | None = None,
    env: Mapping[str, str] | None = None,
) -> BoardObservation:
    """Collect local Boards, re-observing briefly only while one may be starting.

    Without `grace` this is one observation, exactly like `collect_local_boards`.
    """

    settings = grace if grace is not None else StartupGrace(budget_seconds=0.0)
    raw_poll_interval = float(settings.poll_interval_seconds)
    # A non-finite interval is no usable cadence, so it disables the grace the
    # same way zero does rather than reaching `sleep()` as `nan`.
    poll_interval = max(raw_poll_interval, 0.0) if math.isfinite(raw_poll_interval) else 0.0

    def collect() -> Mapping[str, Any]:
        payload = (
            collect_local_boards(command_runner)
            if command_runner is not None
            else collect_local_boards()
        )
        return payload if isinstance(payload, Mapping) else {}

    payload = collect()
    observation = BoardObservation(payload=payload, grace={})
    budget = resolve_board_grace_seconds(settings.budget_seconds, env=env)

    if observation.visible:
        reason = BOARD_GRACE_VISIBLE_IMMEDIATELY
    elif not observation.available:
        reason = BOARD_GRACE_INVENTORY_UNAVAILABLE
    elif budget <= 0 or poll_interval <= 0:
        reason = BOARD_GRACE_DISABLED
    else:
        reason = ""

    if reason:
        return BoardObservation(
            payload=payload,
            grace=_board_grace_detail(
                applied=False,
                reason=reason,
                attempts=1,
                budget_seconds=budget,
                waited_seconds=0.0,
                poll_interval_seconds=poll_interval,
            ),
        )

    started = settings.monotonic()
    attempts = 1
    while True:
        remaining = budget - (settings.monotonic() - started)
        if remaining <= 0:
            break
        settings.sleep(min(poll_interval, remaining))
        payload = collect()
        attempts += 1
        observation = BoardObservation(payload=payload, grace={})
        if observation.visible:
            break
    waited = max(settings.monotonic() - started, 0.0)
    return BoardObservation(
        payload=payload,
        grace=_board_grace_detail(
            applied=True,
            reason=(
                BOARD_GRACE_VISIBLE_AFTER_GRACE
                if observation.visible
                else BOARD_GRACE_NOT_VISIBLE_AFTER_GRACE
            ),
            attempts=attempts,
            budget_seconds=budget,
            waited_seconds=waited,
            poll_interval_seconds=poll_interval,
        ),
    )


def _provider(command: str) -> str:
    executable = os.path.basename(command.split()[0]).lower() if command.split() else ""
    if executable in PROCESS_PROVIDERS:
        return PROCESS_PROVIDERS[executable]
    if executable.startswith("muse-bin-") and len(executable) > len("muse-bin-"):
        return "muse"
    lower = command.lower()
    cli_lanes = {
        "antigravity-cli": "antigravity",
        "claude-audit": "claude",
        "codex-audit": "codex",
        "gemini-cli": "gemini",
        "muse-cli": "muse",
    }
    for command_name, provider in cli_lanes.items():
        if f"code_mower.cli {command_name}" in lower or f"code-mower {command_name}" in lower:
            return provider
    match = re.search(r"\s+--\s+", command)
    if match and ("lane-delivery supervise" in lower or "lane_delivery supervise" in lower):
        child_command = command[match.end():].strip()
        child_provider = _provider(child_command)
        if child_provider:
            return child_provider
    return ""


def _process_display_name(command: str, provider: str) -> str:
    lower = command.lower()
    if re.search(r"\s+--\s+", command) and ("lane-delivery supervise" in lower or "lane_delivery supervise" in lower):
        return provider
    executable = os.path.basename(command.split()[0]) if command.split() else provider
    if executable.lower().startswith("muse-bin-"):
        return "muse"
    return executable


def _lane_cwd(cwd: str) -> bool:
    return bool(cwd and cwd != "/" and not cwd.startswith("/Applications/") and "/.codex/plugins/" not in cwd)


def collect_lane_processes(command_runner: CommandRunner = _run_command) -> dict[str, Any]:
    text = _stdout(command_runner, ["ps", "-axo", "pid=,command="])
    if not text:
        return {"available": False, "processes": [], "message": "local process inventory unavailable"}
    processes = []
    for line in text.splitlines():
        pid_text, _, command = line.strip().partition(" ")
        try:
            pid = int(pid_text)
        except ValueError:
            continue
        provider = "" if pid == os.getpid() else _provider(command)
        cwd = _process_cwd(pid, command_runner) if provider else ""
        if provider and _lane_cwd(cwd):
            process = _process_display_name(command, provider)
            processes.append({"pid": pid, "provider": provider, "process": process, "cwd": cwd})
        if len(processes) >= 12:
            break
    return {"available": True, "processes": processes, "message": ""}


def _redact_local_paths(report: dict[str, Any]) -> None:
    for board in report["local_boards"].get("boards") or []:
        if board.get("cwd"):
            board["cwd"] = LOCAL_PATH_REDACTION
            board["cwd_redacted"] = True
    for process in report["local_processes"].get("processes") or []:
        if process.get("cwd"):
            process["cwd"] = LOCAL_PATH_REDACTION
            process["cwd_redacted"] = True


def _global_next(report: Mapping[str, Any]) -> tuple[str, str]:
    prs = report["remote"].get("pull_requests", [])
    local_active = bool(report["local_boards"].get("boards")) or bool(report["local_processes"].get("processes"))
    if not report["remote"].get("available"):
        return (
            "remote unavailable; inspect local lanes"
            if local_active
            else "remote unavailable; fix GitHub access"
        ), ""
    for action in (
        "restore readable lineage metadata and rerun status",
        "owner action required",
        "fix BLOCKED audit",
        "fix failing check",
        "rebase/behind",
        "requeue stale audit",
        "rerun stale gate",
        "waiting for audits or owner input",
        "waiting for checks",
        "ready for merge or auto-merge",
    ):
        for pr in prs:
            if pr.get("next_action") == action:
                return action, str(pr.get("next_detail") or "")
    return (
        "inspect PRs" if prs else ("local lanes visible; connect them to PR evidence" if local_active else "no active lanes")
    ), ""


def collect_status(
    *,
    repo: str,
    gh_json_runner: GitHubJsonRunner = _run_gh_json,
    command_runner: CommandRunner = _run_command,
    now: datetime | None = None,
    pr_limit: int = 50,
    workflow_limit: int = 20,
    stale_minutes: int = 30,
    show_local_paths: bool = False,
    tracker_config: Mapping[str, Any] | None = None,
    lineage_config: Mapping[str, Any] | None = None,
    jira_reader: tracker_queue.JiraQueueReader | None = None,
    tracker_links: Mapping[tuple[str, str, str], int] | None = None,
    checkout: str | Path | None = None,
    board_inventory_collector: BoardInventoryCollector | None = None,
) -> dict[str, Any]:
    """Collect remote lane state plus local listener and process visibility.

    By default `local_boards` uses `collect_local_boards(command_runner)`
    (process/listener hints only, with `managed` and `restart_recommended`
    unpopulated and rendered as `unknown`) so `lane_status` has no dependency on
    `code_mower.board`. Callers that still need enriched Board inventory fields
    may pass an explicit `board_inventory_collector`.
    """
    observed_at = now or _now()
    local_boards = (
        board_inventory_collector(
            command_runner=command_runner,
            show_local_paths=show_local_paths,
        )
        if board_inventory_collector is not None
        else collect_local_boards(command_runner)
    )
    report = {
        "schema": LANE_STATUS_SCHEMA,
        "repo": repo,
        "generated_at": observed_at.isoformat().replace("+00:00", "Z"),
        "remote": _remote(repo, gh_json_runner, observed_at, pr_limit, workflow_limit, stale_minutes, lineage_config, checkout=checkout),
        "local_boards": local_boards,
        "local_processes": collect_lane_processes(command_runner),
        "orchestrator_lease": session_lease.observe_lease(start=checkout, now=observed_at, repo=repo),
    }
    if not show_local_paths:
        _redact_local_paths(report)
    report["next_action"], report["next_detail"] = _global_next(report)
    if tracker_config is not None and tracker_queue.jira_enabled(tracker_config):
        report["tracker"] = tracker_queue.queue_view(
            tracker_queue.collect_queue(tracker_config, reader=jira_reader, now=observed_at),
            config=tracker_config, remote=report["remote"], now=observed_at,
            stale_minutes=stale_minutes, links=tracker_links,
        )
    return report


def _label_text(labels: Mapping[str, Sequence[str]]) -> str:
    names = [name for key in ("builder", "dispatched", "needs", "done", "blocked") for name in labels.get(key, ())]
    return ", ".join(names) if names else "none"


def _check_text(checks: Sequence[Mapping[str, str]]) -> str:
    return ", ".join(f"{check['name']}={check['state']}" for check in checks) if checks else "none"


LEASE_MESSAGES = {
    "absent": "no orchestrator lease in this checkout",
    "expired": "lease expired; the next session start takes it over",
    "malformed": "local lease file is malformed",
    "unavailable": "local lease is unavailable or no Git checkout was found",
    "other_repository": "this checkout's lease belongs to a different repository",
}


def _lease_text(lease: Mapping[str, Any] | None) -> str:
    state = str((lease or {}).get("state") or "unavailable")
    if state == "active" and lease is not None:
        return (
            f"Orchestrator lease: active provider={lease.get('provider')} expires={lease.get('expires_at')}"
            " (see: code-mower session show --current)"
        )
    return f"Orchestrator lease: {state} ({LEASE_MESSAGES.get(state, 'unknown state')})"


def render_text(report: Mapping[str, Any]) -> str:
    lines = [f"Code Mower lanes status for {report['repo']}", f"Generated: {report['generated_at']}", ""]
    remote = report["remote"]
    errors = "; ".join(remote.get("errors") or ["unavailable"])
    lines.append("GitHub: available" if remote.get("available") else f"GitHub: unavailable ({errors})")
    lines.append("")
    prs = remote.get("pull_requests") or []
    if prs:
        lines.append("Open PRs:")
        for pr in prs:
            stale = " stale" if pr.get("stale") else ""
            lines.append(f"- #{pr['number']} {pr['title']} [{pr['merge_state']}{stale}] {pr['branch']} by {pr['author']} updated {pr['updated_at']}")
            lines.append(f"  labels: {_label_text(pr['labels'])}")
            lines.append(f"  checks: {_check_text(pr['checks'])}")
            lineage = pr.get("lineage") if isinstance(pr.get("lineage"), Mapping) else {}
            if lineage:
                lines.append(
                    f"  lineage: {lineage.get('status') or 'unavailable'} "
                    f"({lineage.get('reason') or 'reason unavailable'})"
                )
                lineage_next = lineage.get("next_action") or lineage.get("owner_action")
                if lineage_next:
                    lines.append(f"  lineage next: {lineage_next}")
            lines.append(f"  next: {pr['next_action']}")
            if pr.get("next_detail"):
                lines.append(f"  detail: {pr['next_detail']}")
            if pr.get("gate_rerun_command") and pr.get("next_action") in GATE_RERUN_ACTIONS:
                lines.append(f"  rerun gate: {pr['gate_rerun_command']}")
    elif remote.get("available"):
        lines.append("Open PRs: none")
    else:
        lines.append("Open PRs: unavailable")
    lines.append("")
    runs = remote.get("workflow_runs") or []
    if runs:
        lines.append("Recent Code Mower workflows:")
    elif remote.get("available"):
        lines.append("Recent Code Mower workflows: none")
    else:
        lines.append("Recent Code Mower workflows: unavailable")
    for run in runs[:5]:
        state = run.get("conclusion") or run.get("status") or "unknown"
        lines.append(f"- {run.get('workflow') or 'workflow'} [{state}] {run.get('branch') or ''} updated {run.get('updated_at') or ''}".rstrip())
    lines.append("")
    alerts = (remote.get("gate_health") or {}).get("alerts") or []
    if alerts:
        lines.append("Gate alerts:")
    elif remote.get("available"):
        lines.append("Gate alerts: none")
    else:
        lines.append("Gate alerts: unavailable")
    lines.extend(f"- {alert['message']}" for alert in alerts[:5])
    lines.append("")
    boards = report["local_boards"].get("boards") or []
    message = report["local_boards"].get("message") or "none visible"
    lines.append("Local boards:" if boards else f"Local boards: none ({message})")
    for board in boards:
        cwd = f" cwd={board['cwd']}" if board.get("cwd") else ""
        url = board.get("url") or f"localhost:{board['port']}"
        managed_state = board.get("managed")
        if managed_state is True:
            managed = f" service={board.get('service_label') or 'unknown'}"
        elif managed_state is False:
            managed = " service=none (transient)"
        else:
            managed = " service=unknown"
        restart_state = board.get("restart_recommended")
        restart_text = (
            str(restart_state).lower()
            if isinstance(restart_state, bool)
            else "unknown"
        )
        lines.append(
            f"- {url} pid={board['pid']} "
            f"process={board['process']} confidence={board['confidence']} "
            f"repo={board.get('repo') or 'unknown'} "
            f"invoking={board.get('invoking_version') or 'unknown'} "
            f"serving={board.get('serving_version') or 'unknown'} "
            f"installed={board.get('installed_version') or 'unknown'} "
            f"restart_recommended={restart_text}"
            f"{managed}{cwd}"
        )
        if board.get("restart_command"):
            lines.append(f"  restart: {board['restart_command']}")
        if board.get("promotion_command"):
            lines.append(f"  promote: {board['promotion_command']}")
    lines.append("")
    processes = report["local_processes"].get("processes") or []
    message = report["local_processes"].get("message") or "none visible"
    lines.append("Local lane processes:" if processes else f"Local lane processes: none ({message})")
    for process in processes[:8]:
        cwd = f" cwd={process['cwd']}" if process.get("cwd") else ""
        lines.append(f"- {process['provider']} pid={process['pid']} process={process['process']}{cwd}")
    lines.extend(["", _lease_text(report.get("orchestrator_lease"))])
    lines.extend(["", f"Next: {report['next_action']}"])
    if "tracker" in report:
        lines.extend(tracker_queue.render_text(report["tracker"]))
    if report.get("next_detail"):
        lines.append(f"Detail: {report['next_detail']}")
    return "\n".join(lines) + "\n"


def main(
    argv: list[str] | None = None,
    *,
    gh_json_runner: GitHubJsonRunner = _run_gh_json,
    command_runner: CommandRunner = _run_command,
    env: Mapping[str, str] | None = None,
    jira_client_factory: Any = None,
) -> int:
    parser = argparse.ArgumentParser(prog="code-mower lanes")
    subparsers = parser.add_subparsers(dest="command", required=True)
    status = subparsers.add_parser("status")
    status.add_argument("--repo", required=True)
    status.add_argument("--config", type=Path)
    status.add_argument("--json", action="store_true")
    status.add_argument("--pr-limit", type=int, default=50)
    status.add_argument("--workflow-limit", type=int, default=20)
    status.add_argument("--stale-minutes", type=int, default=30)
    status.add_argument("--provider-credential-file", default="")
    status.add_argument("--provider-profile", default="")
    status.add_argument("--provider-config-dir", default="")
    status.add_argument("--http-timeout", type=float, default=20.0)
    status.add_argument(
        "--show-local-paths",
        action="store_true",
        help="include local cwd paths for debugging; default output redacts them",
    )
    args = parser.parse_args(list(argv or ()))
    if args.command != "status":  # pragma: no cover - argparse validates choices.
        raise AssertionError(f"unhandled lanes command: {args.command}")
    tracker_config = None
    config_path = args.config if args.config is not None else Path("code-mower.yml")
    if args.config is not None or config_path.is_file():
        try:
            tracker_config = code_mower_config.load_config(config_path)
            if code_mower_config.validate_config(tracker_config):
                raise ValueError("invalid config")
        except (OSError, ValueError, code_mower_config.ConfigError):
            if args.config is not None:
                print("invalid Code Mower config; run code-mower config validate", file=sys.stderr)
                return 2
            tracker_config = None
    jira_reader = (
        tracker_queue.resolve_jira_queue_reader(
            tracker_config,
            credential_file=(
                Path(args.provider_credential_file)
                if args.provider_credential_file
                else None
            ),
            profile=args.provider_profile,
            config_dir=(
                Path(args.provider_config_dir) if args.provider_config_dir else None
            ),
            env=os.environ if env is None else env,
            timeout_seconds=args.http_timeout,
            client_factory=jira_client_factory,
        )
        if tracker_config is not None
        else None
    )
    report = collect_status(
        repo=args.repo,
        gh_json_runner=gh_json_runner,
        command_runner=command_runner,
        pr_limit=args.pr_limit,
        workflow_limit=args.workflow_limit,
        stale_minutes=args.stale_minutes,
        show_local_paths=args.show_local_paths,
        tracker_config=tracker_config,
        lineage_config=tracker_config,
        jira_reader=jira_reader,
        checkout=Path.cwd(),
    )
    output = json.dumps(report, indent=2, sort_keys=True) + "\n" if args.json else render_text(report)
    print(output, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
