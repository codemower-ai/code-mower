"""Fail-closed P2-cap graduation executor and idempotent GitHub follow-up writer (#1252)."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
from typing import Callable, Collection, Iterable, Protocol, Sequence

try:
    from .config import parse_p2_followup_issue
except ImportError:  # pragma: no cover - standalone tools/ copy fallback
    _POS_INT_RE = re.compile(r"^[1-9][0-9]*$")
    def parse_p2_followup_issue(raw: object, *, field_name: str = "audit.p2_followup_issue") -> str | int:
        if isinstance(raw, str) and raw == "auto":
            return "auto"
        if not isinstance(raw, bool) and isinstance(raw, int) and raw >= 1:
            return raw
        if isinstance(raw, str) and _POS_INT_RE.fullmatch(raw):
            return int(raw, 10)
        raise ValueError(f"{field_name} must be 'auto' or a positive integer issue number")
from .file_locks import exclusive_file_lock
from .audit_publication import sanitize_finding_file
from .p2_cap import (
    P2_FOLLOWUP_LABEL, P2CapEvaluation, P2FollowupFinding, _SAFE_REPO_SLUG_RE,
    _check_int, _check_sha, _escape_md_cell, _normalize_finding_ids,
    format_p2_cap_graduation_marker, format_p2_followup_markdown,
)

P2_FOLLOWUP_ENTRY_MARKER_PREFIX = "<!-- CODE_MOWER_P2_FOLLOWUP:"
P2_OWNER_CHECKIN_MARKER_PREFIX = "<!-- CODE_MOWER_P2_OWNER_CHECKIN:"
P2_FOLLOWUP_ISSUE_TITLE = "Code Mower P2 follow-up findings (p2_round_limit)"
_FOLLOWUP_ISSUE_BODY = "Tracked remaining P2 findings graduated under `audit.p2_round_limit`.\n\nEach comment below records a graduated PR head SHA with sanitized finding metadata.\n"
_SAFE_REASON_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:_./ -]{0,99}$")
_ISSUE_URL_RE = re.compile(r"^https://[^/\s]+/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/([1-9][0-9]*)$")
_MAX_GATE_DESCRIPTION_CHARS = 140
CommandRunner = Callable[[Sequence[str], str | None, float], subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class FollowupIssueInfo:
    """Minimal issue metadata for verifying a pinned follow-up target."""
    number: int
    state: str
    is_pull_request: bool = False


@dataclass(frozen=True)
class FollowupIssueComment:
    """Issue comment body with author login and optional ID for trusted deduplication."""
    body: str
    author: str = ""
    comment_id: int | None = None
    created_at: str = ""


class P2GraduationIO(Protocol):
    """Injectable GitHub I/O interface for deterministic P2 graduation execution."""
    def find_open_followup_issue(self, repo: str, *, label: str) -> int | None: ...
    def get_issue(self, repo: str, issue_number: int) -> FollowupIssueInfo | None: ...
    def create_followup_issue(self, repo: str, *, title: str, body: str, label: str) -> int: ...
    def list_issue_comments(self, repo: str, issue_number: int) -> Sequence[str | FollowupIssueComment]: ...
    def post_issue_comment(self, repo: str, issue_number: int, body: str) -> int | None: ...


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


def _normalize_trusted_authors(trusted_authors: Collection[str] | None) -> frozenset[str]:
    if trusted_authors is None:
        return frozenset()
    if isinstance(trusted_authors, (str, bytes)) or any(not isinstance(i, str) or not i.strip() for i in trusted_authors):
        raise ValueError("trusted_authors must be a collection of non-empty login strings")
    return frozenset(i.strip().lower() for i in trusted_authors)


def _default_lock_path(repo_slug: str, followup_target: str | int) -> Path:
    digest = hashlib.sha256(f"{repo_slug.lower()}:{followup_target}".encode("utf-8")).hexdigest()[:16]
    lock_dir = (Path(rt) if (rt := os.environ.get("XDG_RUNTIME_DIR")) else (Path.home() / ".cache" / "code-mower")) / "p2-graduation-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(lock_dir, 0o700)
    except OSError:
        pass
    return lock_dir / f"p2-grad-{digest}.lock"


def format_p2_followup_entry_marker(*, pr_number: int, head_sha: str, remaining_finding_ids: Iterable[str] = ()) -> str:
    """Format an HTML-comment-safe deduplication marker for follow-up issue comments."""
    payload = {"head_sha": _check_sha(head_sha), "pr_number": _check_int(pr_number, "pr_number", min_value=1), "remaining_finding_ids": list(_normalize_finding_ids(remaining_finding_ids))}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e")
    return f"{P2_FOLLOWUP_ENTRY_MARKER_PREFIX} {encoded} -->"


def _matches_followup_comment(comment: str | FollowupIssueComment, *, entry_marker: str, safe_ids: Sequence[str], trusted_set: frozenset[str]) -> bool:
    if not trusted_set or not isinstance(comment, FollowupIssueComment) or not isinstance(comment.body, str) or entry_marker not in comment.body:
        return False
    if not isinstance(comment.author, str) or comment.author.strip().lower() not in trusted_set:
        return False
    visible = comment.body.split(P2_FOLLOWUP_ENTRY_MARKER_PREFIX, 1)[0]
    return all(f"`{fid}`" in visible for fid in safe_ids)


def _format_graduation_comment(
    *, pr_number: int, head_sha: str, evaluation: P2CapEvaluation, followup_issue_ref: str,
    base_ref: str | None = None, base_sha: str | None = None,
) -> str:
    safe_ids = _normalize_finding_ids(evaluation.remaining_finding_ids)
    marker = format_p2_cap_graduation_marker(
        head_sha=head_sha, counted_rounds=evaluation.counted_rounds, limit=evaluation.limit or 1,
        followup_issue=followup_issue_ref, remaining_finding_ids=safe_ids, pr_number=pr_number,
        base_ref=base_ref, base_sha=base_sha,
    )
    return "\n".join([f"## Code Mower P2 cap graduated (`{head_sha[:12]}`)", "", f"- **Counted P2 rounds:** {evaluation.counted_rounds}/{evaluation.limit} (resolved across rounds: {evaluation.resolved_progress_count})", "- **Safety floor:** `P0=0`, `P1=0`, required CI green", f"- **Follow-up issue:** {followup_issue_ref}", f"- **Remaining P2 findings logged:** {len(safe_ids)}", "", marker]) + "\n"


format_p2_graduation_comment = _format_graduation_comment


def _format_owner_decision_comment(*, head_sha: str, evaluation: P2CapEvaluation) -> str:
    safe_ids = _normalize_finding_ids(evaluation.remaining_finding_ids)
    limit_text = str(evaluation.limit) if evaluation.limit is not None else "unset"
    lines = [f"## Code Mower P2 cap reached — owner decision required (`{head_sha[:12]}`)", "", f"- **Counted P2 rounds:** {evaluation.counted_rounds}/{limit_text} (resolved across rounds: {evaluation.resolved_progress_count})", "- **Policy mode:** `audit.p2_limit_require_owner: true` (autonomous graduation disabled)", f"- **Remaining P2 finding IDs:** {len(safe_ids)}"]
    if safe_ids:
        lines.extend(["", *(f"- `{fid}`" for fid in safe_ids)])
    return "\n".join([*lines, "", "Automated fix dispatch is paused pending an owner decision."]) + "\n"


def format_p2_owner_checkin_comment(*, repo_slug: str, pr_number: int, head_sha: str, evaluation: P2CapEvaluation, protected_paths: Sequence[str], owner_decision_label: str = "owner-decision", needs_owner_label: str = "needs-owner", gate_override_label: str = "gate:override") -> str:
    slug, num, sha, safe_ids = _check_repo(repo_slug), _check_int(pr_number, "pr_number", min_value=1), _check_sha(head_sha), _normalize_finding_ids(evaluation.remaining_finding_ids)
    clean_paths = [f"`{_escape_md_cell(sanitize_finding_file(p))}`" for p in protected_paths if isinstance(p, str) and p.strip()]
    path_list = (", ".join(clean_paths[:20]) + (f" (+{len(clean_paths) - 20} more)" if len(clean_paths) > 20 else "")) or "`(protected path)`"
    lines = [f"## Code Mower P2 cap owner check-in (`{sha[:12]}`)", "", f"- **Counted P2 rounds:** {evaluation.counted_rounds}/{evaluation.limit if evaluation.limit is not None else 'unset'} (resolved across rounds: {evaluation.resolved_progress_count})", "- **Safety floor:** `P0=0`, `P1=0`, required CI green", f"- **Protected path(s) modified (auto-graduation disabled):** {path_list}", f"- **Remaining P2 finding IDs:** {len(safe_ids)}", *(["", *(f"- `{fid}`" for fid in safe_ids[:25]), *([f"- *(+{len(safe_ids) - 25} more in latest audit comment)*"] if len(safe_ids) > 25 else [])] if safe_ids else [])]
    decide_cmds = ([f"code-mower decide --id p2-pr-{num}-{i} --scope finding --finding-id {shlex.quote(fid)} --by owner --ref '#<followup-issue>' --note 'Deferred to follow-up' --post --repo {shlex.quote(slug)} --issue {num}" for i, fid in enumerate(safe_ids[:25], start=1)] + ([f"# ... plus {len(safe_ids) - 25} additional finding IDs from latest audit comment"] if len(safe_ids) > 25 else [])) or [f"code-mower decide --id p2-pr-{num}-1 --scope topic --resolves '<finding-topic>' --by owner --ref '#<followup-issue>' --note 'Deferred to follow-up' --post --repo {shlex.quote(slug)} --issue {num}"]
    rm_flags = "".join(f" --remove-label {shlex.quote(lbl)}" for lbl in dict.fromkeys((needs_owner_label, owner_decision_label)) if lbl)
    lines.extend(["", "### Owner next steps", "1. File a follow-up issue if deferring remaining P2 findings, then post `CODE_MOWER_DECISION` waiver(s) (and clear check-in labels if present):", "```bash", *decide_cmds, *([f"gh pr edit {num} --repo {shlex.quote(slug)}{rm_flags}"] if rm_flags else []), "```", *([f"2. Or apply `{_escape_md_cell(gate_override_label)}` on this head SHA to unblock merge:", "```bash", f"gh pr edit {num} --repo {shlex.quote(slug)} --add-label {shlex.quote(gate_override_label)}{rm_flags}", "```"] if gate_override_label else [])])
    return "\n".join([*lines, "", f"{P2_OWNER_CHECKIN_MARKER_PREFIX} head_sha={sha} -->"]) + "\n"


def execute_p2_graduation(
    evaluation: P2CapEvaluation, *, repo: str, pr_number: int, head_sha: str,
    followup_issue_config: str | int, io: P2GraduationIO, dry_run: bool = False,
    findings: Sequence[P2FollowupFinding] = (), trusted_authors: Collection[str] | None = None,
    lock_path: str | Path | None = None,
) -> P2GraduationResult:
    """Execute fail-closed P2-cap graduation and idempotent follow-up issue logging."""
    if not isinstance(evaluation, P2CapEvaluation):
        raise ValueError("evaluation must be a P2CapEvaluation")
    repo_slug, pr_num, sha = _check_repo(repo), _check_int(pr_number, "pr_number", min_value=1), _check_sha(head_sha)
    followup_target, trusted_set = parse_p2_followup_issue(followup_issue_config), _normalize_trusted_authors(trusted_authors)
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run must be a bool")

    if (evaluation.head_sha.strip().lower() if isinstance(evaluation.head_sha, str) else "") != sha:
        return P2GraduationResult("ineligible", "unchanged", "P2 cap graduation ineligible (head_sha_mismatch)", None, "")

    limit_reached = evaluation.limit is not None and not isinstance(evaluation.limit, bool) and evaluation.limit >= 1 and evaluation.counted_rounds >= evaluation.limit
    if evaluation.require_owner and limit_reached and (evaluation.owner_decision_required or evaluation.eligible):
        return P2GraduationResult("owner_decision_needed", "pending", _truncate_desc(f"P2 cap reached ({evaluation.counted_rounds}/{evaluation.limit}); owner decision required"), None, _format_owner_decision_comment(head_sha=sha, evaluation=evaluation))
    if not (evaluation.eligible is True and evaluation.require_owner is False and evaluation.reason == "p2_round_limit_reached" and limit_reached):
        reason = evaluation.reason if isinstance(evaluation.reason, str) and _SAFE_REASON_RE.fullmatch(evaluation.reason) else "ineligible"
        return P2GraduationResult("ineligible", "unchanged", _truncate_desc(f"P2 cap graduation ineligible ({reason})"), None, "")

    safe_ids = _normalize_finding_ids(evaluation.remaining_finding_ids)
    entry_marker = format_p2_followup_entry_marker(pr_number=pr_num, head_sha=sha, remaining_finding_ids=safe_ids)
    followup_md = format_p2_followup_markdown(repo_slug=repo_slug, pr_number=pr_num, head_sha=sha, evaluation=evaluation, findings=findings)
    if missing_ids := [fid for fid in safe_ids if f"`{fid}`" not in followup_md]:
        followup_md = f"{followup_md.rstrip()}\n\n**Additional remaining P2 finding IDs:**\n" + "\n".join(f"- `{fid}`" for fid in missing_ids) + "\n"
    followup_comment_body = f"{followup_md.rstrip()}\n\n{entry_marker}\n"

    lock_cm = nullcontext() if dry_run else exclusive_file_lock(lock_path if lock_path is not None else _default_lock_path(repo_slug, followup_target))
    with lock_cm:
        created_issue = False
        if followup_target == "auto":
            found = io.find_open_followup_issue(repo_slug, label=P2_FOLLOWUP_LABEL)
            if found is not None:
                issue_number = _check_int(found, "followup_issue", min_value=1)
            elif dry_run:
                return P2GraduationResult("dry_run", "unchanged", _truncate_desc(f"Dry run: would create {P2_FOLLOWUP_LABEL} issue and graduate ({evaluation.counted_rounds}/{evaluation.limit})"), None, "", False, False, None, followup_comment_body)
            else:
                issue_number = _check_int(io.create_followup_issue(repo_slug, title=P2_FOLLOWUP_ISSUE_TITLE, body=_FOLLOWUP_ISSUE_BODY, label=P2_FOLLOWUP_LABEL), "followup_issue", min_value=1)
                created_issue = True
                canonical = io.find_open_followup_issue(repo_slug, label=P2_FOLLOWUP_LABEL)
                if canonical is not None and _check_int(canonical, "followup_issue", min_value=1) < issue_number:
                    duplicate_number, issue_number, created_issue = issue_number, canonical, False
                    if callable(close_fn := getattr(io, "close_issue", None)) and not io.list_issue_comments(repo_slug, duplicate_number):
                        close_fn(repo_slug, duplicate_number, comment=f"Closing duplicate follow-up tracker; converged on {repo_slug}#{canonical}.")
        else:
            issue_number = followup_target
            info = io.get_issue(repo_slug, issue_number)
            if not isinstance(info, FollowupIssueInfo) or info.number != issue_number or info.is_pull_request or info.state.strip().lower() != "open":
                return P2GraduationResult("ineligible", "unchanged", "P2 cap graduation ineligible (invalid_followup_issue)", None, "")

        reused_comment = (not created_issue) and bool(trusted_set) and any(_matches_followup_comment(c, entry_marker=entry_marker, safe_ids=safe_ids, trusted_set=trusted_set) for c in io.list_issue_comments(repo_slug, issue_number))
        if not dry_run and not reused_comment:
            posted_id = io.post_issue_comment(repo_slug, issue_number, followup_comment_body)
            if posted_id is not None and bool(trusted_set):
                cid = _check_int(posted_id, "comment_id", min_value=1)
                winner_ids = [c.comment_id for c in io.list_issue_comments(repo_slug, issue_number) if isinstance(c, FollowupIssueComment) and isinstance(c.comment_id, int) and not isinstance(c.comment_id, bool) and c.comment_id >= 1 and _matches_followup_comment(c, entry_marker=entry_marker, safe_ids=safe_ids, trusted_set=trusted_set)]
                if winner_ids and min(winner_ids) < cid:
                    if callable(del_fn := getattr(io, "delete_issue_comment", None)):
                        del_fn(repo_slug, cid)
                    reused_comment = True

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

    def _json(self, raw: str, *, action: str) -> object:
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"gh {action} returned invalid JSON") from exc

    def find_open_followup_issue(self, repo: str, *, label: str) -> int | None:
        slug, lbl = _check_repo(repo), _check_label(label)
        data = self._json(self._run(["issue", "list", "--repo", slug, "--state", "open", "--label", lbl, "--limit", "100", "--json", "number"], action="issue list").stdout or "[]", action="issue list")
        if not isinstance(data, list):
            raise RuntimeError("gh issue list returned non-list JSON")
        numbers = [item["number"] for item in data if isinstance(item, dict) and isinstance(item.get("number"), int) and not isinstance(item.get("number"), bool) and item["number"] >= 1]
        return min(numbers) if numbers else None

    def get_issue(self, repo: str, issue_number: int) -> FollowupIssueInfo | None:
        slug, num = _check_repo(repo), _check_int(issue_number, "issue_number", min_value=1)
        proc = self._runner([self._gh_bin, "api", f"repos/{slug}/issues/{num}"], None, self._timeout)
        if proc.returncode != 0:
            if "404" in (err := (proc.stderr or "").lower()) or "not found" in err:
                return None
            raise RuntimeError(f"gh api issue failed (exit {proc.returncode})")
        data = self._json(proc.stdout or "{}", action="api issue")
        if not isinstance(data, dict) or not isinstance(data.get("number"), int) or isinstance(data.get("number"), bool) or not isinstance(data.get("state"), str):
            raise RuntimeError("gh api issue returned unexpected JSON shape")
        return FollowupIssueInfo(number=data["number"], state=data["state"], is_pull_request=data.get("pull_request") is not None)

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

    def close_issue(self, repo: str, issue_number: int, *, comment: str = "") -> None:
        slug, num = _check_repo(repo), _check_int(issue_number, "issue_number", min_value=1)
        args = ["issue", "close", str(num), "--repo", slug, "--reason", "not planned"]
        if comment:
            if "\n" in comment or "\r" in comment:
                raise ValueError("comment must be a single line")
            args.extend(["--comment", comment])
        self._run(args, action="issue close")

    def list_issue_comments(self, repo: str, issue_number: int) -> Sequence[FollowupIssueComment]:
        slug, num = _check_repo(repo), _check_int(issue_number, "issue_number", min_value=1)
        raw = self._json(self._run(["api", "--paginate", "--slurp", f"repos/{slug}/issues/{num}/comments?per_page=100"], action="api issue comments").stdout or "[]", action="api issue comments")
        if not isinstance(raw, list):
            raise RuntimeError("gh api issue comments returned non-list JSON")
        items = [e for page in raw for e in (page if isinstance(page, list) else [page])]
        return tuple(FollowupIssueComment(item["body"], u["login"] if isinstance(u := item.get("user"), dict) and isinstance(u.get("login"), str) else "", cid if isinstance(cid := item.get("id"), int) and not isinstance(cid, bool) and cid >= 1 else None, str(item.get("created_at") or "")) for item in items if isinstance(item, dict) and isinstance(item.get("body"), str))

    def post_issue_comment(self, repo: str, issue_number: int, body: str) -> int | None:
        slug, num = _check_repo(repo), _check_int(issue_number, "issue_number", min_value=1)
        proc = self._run(["api", "-X", "POST", f"repos/{slug}/issues/{num}/comments", "--input", "-"], action="api issue comment", stdin_text=json.dumps({"body": body}))
        data = self._json(proc.stdout or "{}", action="api issue comment")
        return cid if isinstance(data, dict) and isinstance(cid := data.get("id"), int) and not isinstance(cid, bool) and cid >= 1 else None

    def delete_issue_comment(self, repo: str, comment_id: int) -> None:
        slug, cid = _check_repo(repo), _check_int(comment_id, "comment_id", min_value=1)
        self._run(["api", "-X", "DELETE", f"repos/{slug}/issues/comments/{cid}"], action="api delete issue comment")
