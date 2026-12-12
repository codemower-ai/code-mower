"""Fail-closed P2-cap graduation executor and idempotent GitHub follow-up writer (#1252)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
import subprocess
from typing import Callable, Protocol, Sequence

from .config import parse_p2_followup_issue
from .p2_cap import (
    P2_FOLLOWUP_LABEL, P2CapEvaluation, P2FollowupFinding, _SAFE_REPO_SLUG_RE,
    _check_int, _check_sha, _normalize_finding_ids,
    format_p2_cap_graduation_marker, format_p2_followup_markdown,
)

P2_FOLLOWUP_ENTRY_MARKER_PREFIX = "<!-- CODE_MOWER_P2_FOLLOWUP:"
P2_FOLLOWUP_ISSUE_TITLE = "Code Mower P2 follow-up findings (p2_round_limit)"
_FOLLOWUP_ISSUE_BODY = "Tracked remaining P2 findings graduated under `audit.p2_round_limit`.\n\nEach comment below records a graduated PR head SHA with sanitized finding metadata.\n"
_SAFE_REASON_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:_./ -]{0,99}$")
_ISSUE_URL_RE = re.compile(r"^https://[^/\s]+/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/([1-9][0-9]*)$")
_MAX_GATE_DESCRIPTION_CHARS = 140

CommandRunner = Callable[[Sequence[str], str | None, float], subprocess.CompletedProcess[str]]


class P2GraduationIO(Protocol):
    """Injectable GitHub I/O interface for deterministic P2 graduation execution."""
    def find_open_followup_issue(self, repo: str, *, label: str) -> int | None: ...
    def create_followup_issue(self, repo: str, *, title: str, body: str, label: str) -> int: ...
    def list_issue_comments(self, repo: str, issue_number: int) -> Sequence[str]: ...
    def post_issue_comment(self, repo: str, issue_number: int, body: str) -> None: ...


@dataclass(frozen=True)
class P2GraduationResult:
    """Outcome of executing bounded P2-cap graduation for a PR head."""
    action: str
    gate_state: str
    gate_description: str
    followup_issue_ref: str | None
    graduation_comment_body: str
    created_issue: bool = False
    reused_comment: bool = False
    followup_issue_number: int | None = None
    followup_comment_body: str = ""


def _check_repo(repo: object) -> str:
    if not isinstance(repo, str) or not _SAFE_REPO_SLUG_RE.fullmatch(repo) or ".." in repo:
        raise ValueError("repo must be a valid 'owner/repo' slug")
    return repo


def _check_label(label: object) -> str:
    if not isinstance(label, str) or not _SAFE_LABEL_RE.fullmatch(label):
        raise ValueError("label must be a safe non-empty label name")
    return label


def _truncate_desc(text: str) -> str:
    return text if len(text) <= _MAX_GATE_DESCRIPTION_CHARS else text[: _MAX_GATE_DESCRIPTION_CHARS - 3] + "..."


def _safe_reason(reason: object) -> str:
    return reason if isinstance(reason, str) and _SAFE_REASON_RE.fullmatch(reason) else "ineligible"


def format_p2_followup_entry_marker(*, pr_number: int, head_sha: str) -> str:
    """Format an HTML-comment-safe deduplication marker for follow-up issue comments."""
    payload = json.dumps({"head_sha": _check_sha(head_sha), "pr_number": _check_int(pr_number, "pr_number", min_value=1)}, sort_keys=True, separators=(",", ":"))
    return f"{P2_FOLLOWUP_ENTRY_MARKER_PREFIX} {payload} -->"


def _format_graduation_comment(*, pr_number: int, head_sha: str, evaluation: P2CapEvaluation, followup_issue_ref: str) -> str:
    safe_ids = _normalize_finding_ids(evaluation.remaining_finding_ids)
    marker = format_p2_cap_graduation_marker(
        head_sha=head_sha, counted_rounds=evaluation.counted_rounds,
        limit=evaluation.limit or 1, followup_issue=followup_issue_ref,
        remaining_finding_ids=safe_ids, pr_number=pr_number,
    )
    return "\n".join([
        f"## Code Mower P2 cap graduated (`{head_sha[:12]}`)", "",
        f"- **Counted P2 rounds:** {evaluation.counted_rounds}/{evaluation.limit} (resolved across rounds: {evaluation.resolved_progress_count})",
        "- **Safety floor:** `P0=0`, `P1=0`, required CI green",
        f"- **Follow-up issue:** {followup_issue_ref}",
        f"- **Remaining P2 findings logged:** {len(safe_ids)}", "", marker,
    ]) + "\n"


def _format_owner_decision_comment(*, head_sha: str, evaluation: P2CapEvaluation) -> str:
    safe_ids = _normalize_finding_ids(evaluation.remaining_finding_ids)
    limit_text = str(evaluation.limit) if evaluation.limit is not None else "unset"
    lines = [
        f"## Code Mower P2 cap reached — owner decision required (`{head_sha[:12]}`)", "",
        f"- **Counted P2 rounds:** {evaluation.counted_rounds}/{limit_text} (resolved across rounds: {evaluation.resolved_progress_count})",
        "- **Policy mode:** `audit.p2_limit_require_owner: true` (autonomous graduation disabled)",
        f"- **Remaining P2 finding IDs:** {len(safe_ids)}",
    ]
    if safe_ids:
        lines.extend(["", *(f"- `{fid}`" for fid in safe_ids)])
    return "\n".join([*lines, "", "Automated fix dispatch is paused pending an owner decision."]) + "\n"


def execute_p2_graduation(
    evaluation: P2CapEvaluation, *, repo: str, pr_number: int, head_sha: str,
    followup_issue_config: str | int, io: P2GraduationIO, dry_run: bool = False,
    findings: Sequence[P2FollowupFinding] = (),
) -> P2GraduationResult:
    """Execute fail-closed P2-cap graduation and idempotent follow-up issue logging."""
    if not isinstance(evaluation, P2CapEvaluation):
        raise ValueError("evaluation must be a P2CapEvaluation")
    repo_slug, pr_num, sha = _check_repo(repo), _check_int(pr_number, "pr_number", min_value=1), _check_sha(head_sha)
    followup_target = parse_p2_followup_issue(followup_issue_config)
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run must be a bool")

    limit_reached = evaluation.limit is not None and not isinstance(evaluation.limit, bool) and evaluation.limit >= 1 and evaluation.counted_rounds >= evaluation.limit
    if evaluation.require_owner and limit_reached and (evaluation.owner_decision_required or evaluation.eligible):
        return P2GraduationResult(
            "owner_decision_needed", "pending",
            _truncate_desc(f"P2 cap reached ({evaluation.counted_rounds}/{evaluation.limit}); owner decision required"),
            None, _format_owner_decision_comment(head_sha=sha, evaluation=evaluation),
        )
    if not (evaluation.eligible is True and evaluation.require_owner is False and evaluation.reason == "p2_round_limit_reached" and limit_reached):
        return P2GraduationResult("ineligible", "unchanged", _truncate_desc(f"P2 cap graduation ineligible ({_safe_reason(evaluation.reason)})"), None, "")

    entry_marker = format_p2_followup_entry_marker(pr_number=pr_num, head_sha=sha)
    followup_md = format_p2_followup_markdown(repo_slug=repo_slug, pr_number=pr_num, head_sha=sha, evaluation=evaluation, findings=findings)
    followup_comment_body = f"{followup_md.rstrip()}\n\n{entry_marker}\n"

    created_issue = False
    if followup_target == "auto":
        found = io.find_open_followup_issue(repo_slug, label=P2_FOLLOWUP_LABEL)
        if found is not None:
            issue_number = _check_int(found, "followup_issue", min_value=1)
        elif dry_run:
            return P2GraduationResult(
                "dry_run", "unchanged",
                _truncate_desc(f"Dry run: would create {P2_FOLLOWUP_LABEL} issue and graduate ({evaluation.counted_rounds}/{evaluation.limit})"),
                None, "", False, False, None, followup_comment_body,
            )
        else:
            issue_number = _check_int(io.create_followup_issue(repo_slug, title=P2_FOLLOWUP_ISSUE_TITLE, body=_FOLLOWUP_ISSUE_BODY, label=P2_FOLLOWUP_LABEL), "followup_issue", min_value=1)
            created_issue = True
    else:
        issue_number = followup_target

    if created_issue:
        reused_comment = False
        io.post_issue_comment(repo_slug, issue_number, followup_comment_body)
    else:
        reused_comment = any(isinstance(body, str) and entry_marker in body for body in io.list_issue_comments(repo_slug, issue_number))
        if not dry_run and not reused_comment:
            io.post_issue_comment(repo_slug, issue_number, followup_comment_body)

    issue_ref = f"{repo_slug}#{issue_number}"
    grad_comment = _format_graduation_comment(pr_number=pr_num, head_sha=sha, evaluation=evaluation, followup_issue_ref=issue_ref)
    if dry_run:
        return P2GraduationResult("dry_run", "unchanged", _truncate_desc(f"Dry run: would graduate P2 cap ({evaluation.counted_rounds}/{evaluation.limit}) to {issue_ref}"), issue_ref, grad_comment, False, reused_comment, issue_number, followup_comment_body)
    return P2GraduationResult("graduated", "success", _truncate_desc(f"P2 cap graduated ({evaluation.counted_rounds}/{evaluation.limit}); follow-up {issue_ref}"), issue_ref, grad_comment, created_issue, reused_comment, issue_number, followup_comment_body)


def _default_runner(cmd: Sequence[str], stdin_text: str | None, timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(cmd), input=stdin_text, capture_output=True, text=True, check=False, timeout=timeout)


class GhP2GraduationIO:
    """Real `gh` CLI adapter implementing P2GraduationIO."""

    def __init__(self, *, gh_bin: str = "gh", timeout_seconds: float = 30.0, runner: CommandRunner = _default_runner) -> None:
        self._gh_bin, self._timeout, self._runner = gh_bin, timeout_seconds, runner

    def _run(self, args: Sequence[str], *, action: str, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
        proc = self._runner([self._gh_bin, *args], stdin_text, self._timeout)
        if proc.returncode != 0:
            raise RuntimeError(f"gh {action} failed (exit {proc.returncode})")
        return proc

    def find_open_followup_issue(self, repo: str, *, label: str) -> int | None:
        slug, lbl = _check_repo(repo), _check_label(label)
        proc = self._run(["issue", "list", "--repo", slug, "--state", "open", "--label", lbl, "--limit", "100", "--json", "number"], action="issue list")
        try:
            data = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise RuntimeError("gh issue list returned invalid JSON") from exc
        if not isinstance(data, list):
            raise RuntimeError("gh issue list returned non-list JSON")
        numbers = [item["number"] for item in data if isinstance(item, dict) and isinstance(item.get("number"), int) and not isinstance(item.get("number"), bool) and item["number"] >= 1]
        return min(numbers) if numbers else None

    def create_followup_issue(self, repo: str, *, title: str, body: str, label: str) -> int:
        if not isinstance(title, str) or not title.strip() or "\n" in title or "\r" in title:
            raise ValueError("title must be a non-empty single-line string")
        slug, lbl = _check_repo(repo), _check_label(label)
        args = ["issue", "create", "--repo", slug, "--title", title, "--label", lbl, "--body-file", "-"]
        proc = self._runner([self._gh_bin, *args], body, self._timeout)
        if proc.returncode != 0 and "label" in (proc.stderr or "").lower() and "not found" in (proc.stderr or "").lower():
            self._runner([self._gh_bin, "label", "create", lbl, "--repo", slug, "--color", "FBCA04", "--description", "Tracked P2 follow-up findings from p2_round_limit graduation"], None, self._timeout)
            proc = self._runner([self._gh_bin, *args], body, self._timeout)
        if proc.returncode != 0:
            raise RuntimeError(f"gh issue create failed (exit {proc.returncode})")
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        match = _ISSUE_URL_RE.fullmatch(lines[-1] if lines else "")
        if match is None or match.group(1).lower() != slug.lower():
            raise RuntimeError("gh issue create did not return a valid repository issue URL")
        return int(match.group(2))

    def list_issue_comments(self, repo: str, issue_number: int) -> Sequence[str]:
        slug, num = _check_repo(repo), _check_int(issue_number, "issue_number", min_value=1)
        proc = self._run(["api", "--paginate", "--slurp", f"repos/{slug}/issues/{num}/comments?per_page=100"], action="api issue comments")
        try:
            raw = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise RuntimeError("gh api issue comments returned invalid JSON") from exc
        if not isinstance(raw, list):
            raise RuntimeError("gh api issue comments returned non-list JSON")
        items = [entry for page in raw for entry in (page if isinstance(page, list) else [page])]
        return tuple(item["body"] for item in items if isinstance(item, dict) and isinstance(item.get("body"), str))

    def post_issue_comment(self, repo: str, issue_number: int, body: str) -> None:
        slug, num = _check_repo(repo), _check_int(issue_number, "issue_number", min_value=1)
        self._run(["issue", "comment", str(num), "--repo", slug, "--body-file", "-"], action="issue comment", stdin_text=body)
