"""Fail-closed PR stewarding planners and sanitized CI comment formatter (v3.2.0)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .. import audit_publication as publication

STEWARD_CI_COMMENT_MARKER = "<!-- CODE_MOWER_STEWARD_CI -->"
MAX_STEWARD_CI_COMMENT_CHARS, MAX_CHECK_NAME_CHARS, MAX_URL_CHARS = 8192, 120, 512

_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
ALLOWED_FAILURE_CONCLUSIONS = frozenset({"failure", "timed_out", "action_required", "cancelled", "startup_failure", "stale", "error"})
_SAFE_MENTION_RE = re.compile(r"^@[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}\Z")
_FORBIDDEN_DIRECTIVE_RE = re.compile(r"(?i)CODE_MOWER_(?:DECISION|AUDIT_VERDICT|BUILDER)\b")
_SAFE_GH_CHECK_PATH_RE = re.compile(r"^/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/(?:actions/runs/[1-9][0-9]*(?:/job/[1-9][0-9]*)?|runs/[1-9][0-9]*|checks/[1-9][0-9]*|commit/[0-9a-fA-F]{40}(?:/checks)?)$")
_TABLE_META_RE = re.compile(r"[|`\[\]<>]+")


@dataclass(frozen=True)
class StewardBranchUpdatePlan:
    should_update: bool; reason: str; expected_head_sha: str | None = None  # noqa: E702


def plan_behind_base_update(*, enabled: bool, repo_mode: str, is_open: bool, is_draft: bool, is_fork: bool, mergeable: bool | None, mergeable_state: str | None, head_sha: str, has_protected_paths: bool, recent_update_count: int = 0, max_updates_per_pr: int = 3) -> StewardBranchUpdatePlan:
    """Return should_update=True strictly for conflict-free behind-base active PRs."""
    for cond, reason in ((enabled is not True, "disabled"), (repo_mode != "active", "repo_not_active"), (is_open is not True, "pr_not_open"), (is_draft is not False, "draft_pr"), (is_fork is not False, "fork_pr"), (has_protected_paths is not False, "protected_paths")):
        if cond: return StewardBranchUpdatePlan(False, reason)  # noqa: E701
    sha = head_sha.strip().lower() if isinstance(head_sha, str) else ""
    if _SHA40_RE.fullmatch(sha) is None: return StewardBranchUpdatePlan(False, "invalid_head_sha")  # noqa: E701
    if mergeable is not True: return StewardBranchUpdatePlan(False, "not_mergeable")  # noqa: E701
    if not isinstance(mergeable_state, str) or mergeable_state.strip().lower() != "behind": return StewardBranchUpdatePlan(False, "not_behind")  # noqa: E701
    if type(recent_update_count) is not int or recent_update_count < 0 or type(max_updates_per_pr) is not int or max_updates_per_pr < 1 or recent_update_count >= max_updates_per_pr:
        return StewardBranchUpdatePlan(False, "update_limit_reached")
    return StewardBranchUpdatePlan(True, "behind_base_conflict_free", sha)


def _sanitize_mention(raw: str | None) -> str | None:
    cleaned = raw.strip() if isinstance(raw, str) else ""
    return None if (not cleaned or "<!--" in cleaned or "-->" in cleaned or _SAFE_MENTION_RE.fullmatch(cleaned) is None or _FORBIDDEN_DIRECTIVE_RE.search(cleaned) or publication.contains_unsafe_finding_text(cleaned[1:], check_high_entropy=False)) else cleaned


def _sanitize_check_name(raw: Any) -> str:
    if not isinstance(raw, str) or "<!--" in raw or "-->" in raw or "://" in raw or "www." in raw.lower(): return "[redacted-check]"  # noqa: E701
    full = " ".join(_TABLE_META_RE.sub(" ", raw).split()).strip()
    if not full or _FORBIDDEN_DIRECTIVE_RE.search(raw) or _FORBIDDEN_DIRECTIVE_RE.search(full) or publication.contains_unsafe_finding_text(raw) or publication.contains_unsafe_finding_text(full):
        return "[redacted-check]"
    return full[:MAX_CHECK_NAME_CHARS]


def _sanitize_github_url(raw: Any) -> str | None:
    url = raw.strip() if isinstance(raw, str) else ""
    if not url or len(url) > MAX_URL_CHARS or any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in url): return None  # noqa: E701
    try: p = urlsplit(url)  # noqa: E701
    except ValueError: return None  # noqa: E701
    return url if (p.scheme == "https" and p.netloc.lower() == "github.com" and p.username is None and p.password is None and not p.query and not p.fragment and ".." not in p.path.split("/") and _SAFE_GH_CHECK_PATH_RE.fullmatch(p.path) is not None and not publication.contains_unsafe_finding_text(p.path.replace("/", " "), check_high_entropy=False)) else None


def format_steward_ci_comment(
    *, pr_number: int, head_sha: str, failing_checks: Sequence[Mapping[str, Any]],
    builder_mention: str | None = None, resolved: bool = False,
) -> str:
    """Format one bounded, sanitized rolling PR steward CI status comment."""
    if type(pr_number) is not int or pr_number <= 0: raise ValueError("pr_number must be a positive integer")  # noqa: E701
    sha = head_sha.strip().lower() if isinstance(head_sha, str) else ""
    if _SHA40_RE.fullmatch(sha) is None: raise ValueError("head_sha must be a 40-char hex SHA")  # noqa: E701
    short, footer = sha[:7], f"\n\n{STEWARD_CI_COMMENT_MARKER}"
    if resolved:
        return f"### Code Mower PR Steward — CI Green ({short})\n\nAll CI checks on PR #{pr_number} (`{short}`) are now passing.{footer}"
    prefix = f"{m} — " if (m := _sanitize_mention(builder_mention)) else ""
    ordered = sorted({
        (
            _sanitize_check_name(it.get("name") or it.get("context")),
            raw_c if (raw_c := str(it.get("conclusion") or it.get("state") or "").strip().lower()) in ALLOWED_FAILURE_CONCLUSIONS else "failed",
            f"[details]({u})" if (u := next((s for k in ("html_url", "details_url", "target_url") if (s := _sanitize_github_url(it.get(k)))), None)) else "—",
        )
        for it in failing_checks if isinstance(it, Mapping)
    }) or [("(failing check)", "failure", "—")]
    lines = [f"### Code Mower PR Steward — CI Failure ({short})\n\n{prefix}CI failed on PR #{pr_number} (`{short}`). Fix the failing checks below and push an update.\n\n| Check | Conclusion | Link |\n| --- | --- | --- |"]
    included = 0
    for idx, (name, conc, link) in enumerate(ordered):
        row, rem = f"| `{name}` | `{conc}` | {link} |", len(ordered) - (idx + 1)
        omit = f"\n\n_… and {rem} more failing check(s) omitted._" if rem > 0 else ""
        if len("\n".join((*lines, row)) + omit + footer) > MAX_STEWARD_CI_COMMENT_CHARS: break  # noqa: E701
        lines.append(row); included += 1  # noqa: E702
    body = "\n".join(lines) + (f"\n\n_… and {len(ordered) - included} more failing check(s) omitted._" if included < len(ordered) else "")
    res = body + footer
    return res[: MAX_STEWARD_CI_COMMENT_CHARS - len(footer)] + footer if len(res) > MAX_STEWARD_CI_COMMENT_CHARS else res
