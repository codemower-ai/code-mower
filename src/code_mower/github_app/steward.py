"""Fail-closed PR stewarding planners, CI summarization, comment formatting, branch updates, and opt-in auto-merge."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .. import audit_publication as publication, vendor_families
from . import policy_parity, pr_ops_parity
from .auth import GitHubAppAuthError, GitHubAppRateLimitError
from .client import GitHubAPIError, RateLimitExceededError, STEWARD_CI_COMMENT_MARKER as STEWARD_CI_COMMENT_MARKER
from .gate_decisions import DEFAULT_PROTECTED_PATH_PREFIXES
from .gate_evaluator import (
    FAILING_CHECK_CONCLUSIONS,
    NON_TERMINAL_CHECK_STATUSES,
    PASSING_CHECK_CONCLUSIONS,
    RECOGNIZED_BUILDER_LANES,
    _INTERNAL_HOUSEKEEPING_CHECK_RE,
    _NON_AGENT_BUILDER_LANES,
    _builder_vendors,
    _extract_actions_run_id,
    _has_owner_changes_requested,
    _is_internal_code_mower_check,
    _normalize_audit_lane,
    _resolve_builder_vendor,
    _verified_external_bot_commit_author,
    _verified_external_bot_pr_author,
)
from .models import GateVerdict, PullRequestSnapshot, _normalize_changed_file_entry
from .profiles import GATE_STATUS_CONTEXT, PermissionProfileError
from .runtime import _FATAL_AUTH_ERRORS
from .state_store import GateStateStoreError

if TYPE_CHECKING:
    from .client import StatusPublishResult

LOGGER = logging.getLogger(__name__)

MAX_STEWARD_CI_COMMENT_CHARS, MAX_CHECK_NAME_CHARS, MAX_URL_CHARS = 8192, 120, 512

_AUTO_MERGE_GATE_PROTECTED_PATHS: tuple[str, ...] = ("gate/", "src/code_mower/", "tools/")
_SAFE_BUILDER_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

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


def _branch_tag_for(reconciler: Any, default_branch: str) -> str:
    if not default_branch:
        return ""
    fn = getattr(reconciler, "_branch_tag", policy_parity.RepoPolicyManager.branch_tag)
    return str(fn(default_branch))


def _is_fork_pr(pr_obj: Mapping[str, Any], *, slug: str, repo_id: int | None) -> bool:
    hr = pr_obj["head"].get("repo") if isinstance(pr_obj.get("head"), Mapping) else None
    return (
        not isinstance(hr, Mapping)
        or str(hr.get("full_name") or "").strip().lower() != slug
        or (repo_id is not None and type(hr.get("id")) is int and hr["id"] != repo_id)
    )


def _lineage_control_fingerprints(
    items: Sequence[Mapping[str, Any]],
) -> tuple[tuple[Any, str, tuple[str, ...]], ...]:
    return tuple(
        (
            cm.get("id"),
            str((cm.get("user") or {}).get("login") if isinstance(cm.get("user"), Mapping) else "").strip().lower(),
            ct,
        )
        for cm in items
        if isinstance(cm, Mapping) and (ct := pr_ops_parity.lineage_core.lineage_control_comments(cm.get("body", "")))
    )


def _comments_complete(pr_obj: Mapping[str, Any], items: Sequence[Mapping[str, Any]]) -> bool:
    cnt = pr_obj.get("comments")
    ids = {c["id"] for c in items if isinstance(c, Mapping) and type(c.get("id")) is int and c["id"] > 0}
    return type(cnt) is int and cnt >= 0 and len(ids) == len(items) and len(ids) >= cnt


def _pr_head_sha(pr_obj: Mapping[str, Any] | None) -> str | None:
    raw = (
        str(pr_obj["head"].get("sha") or "").strip().lower()
        if isinstance(pr_obj, Mapping) and isinstance(pr_obj.get("head"), Mapping)
        else ""
    )
    return raw if policy_parity._FULL_SHA_RE.fullmatch(raw) else None


def _find_steward_comment(
    items: Sequence[Mapping[str, Any]], *, bot_login: str
) -> tuple[int, str] | None:
    matches = [
        (cid, bt)
        for cm in items
        if isinstance(cm, Mapping)
        and type(cid := cm.get("id")) is int
        and cid > 0
        and isinstance(u := cm.get("user"), Mapping)
        and str(u.get("login") or "").strip().lower() == bot_login
        and str(u.get("type") or "").strip().lower() in {"", "bot"}
        and isinstance(bt := cm.get("body"), str)
        and bt.count("<!--") == 1
        and bt.count("-->") == 1
        and re.findall(r"<!--.*?-->", bt, re.S) == [STEWARD_CI_COMMENT_MARKER]
    ]
    return max(matches, default=None, key=lambda item: item[0])


def _has_protected_paths_for_steward(
    snapshot: PullRequestSnapshot,
    confirmed_pr: Mapping[str, Any],
    *,
    policy: policy_parity.RepoPolicy,
) -> bool:
    if snapshot.changed_files is None or snapshot.changed_files_incomplete:
        return True
    norm_files = [e for raw in snapshot.changed_files if (e := _normalize_changed_file_entry(raw)) is not None]
    distinct_names = {e.filename for e in norm_files if e.filename}
    if (
        len(norm_files) != len(snapshot.changed_files)
        or len(distinct_names) != len(norm_files)
        or snapshot.changed_files_count not in (None, len(distinct_names))
        or (type(confirmed_pr.get("changed_files")) is int and len(distinct_names) != confirmed_pr["changed_files"])
        or any(e.status == "renamed" and not e.previous_filename for e in norm_files)
    ):
        return True
    paths = [p for e in norm_files for p in ((e.filename, e.previous_filename) if e.previous_filename else (e.filename,)) if p]
    eff_prot = tuple(
        dict.fromkeys(
            (
                *DEFAULT_PROTECTED_PATH_PREFIXES,
                *policy_parity.cm_config.DEFAULT_PROTECTED_PATHS,
                *_AUTO_MERGE_GATE_PROTECTED_PATHS,
                *policy.protected_paths,
            )
        )
    )
    try:
        return bool(policy_parity.cm_config.matched_protected_paths(paths, eff_prot))
    except ValueError:
        return True


def summarize_snapshot_ci_for_steward(snapshot: PullRequestSnapshot) -> tuple[list[dict[str, str]], bool, bool]:
    """Summarize snapshot check runs and commit statuses with exact gate semantics."""
    slug, head_sha = snapshot.repo, snapshot.head_sha.lower()
    failing: list[dict[str, str]] = []
    pending_ci = passing_ci = False
    for run in snapshot.check_runs:
        name = str(run.get("name") or "").strip()
        app_slug = str(run["app"].get("slug") or "").strip().lower() if isinstance(run.get("app"), Mapping) else None
        run_id = _extract_actions_run_id(run, slug) if app_slug == "github-actions" else None
        raw_sid = run["check_suite"].get("id") if isinstance(run.get("check_suite"), Mapping) else None
        sid = raw_sid if type(raw_sid) is int and raw_sid > 0 else None
        rsha = str(run.get("head_sha") or "").strip().lower()
        wf_path = snapshot.verified_check_workflows.get((run_id, sid)) if (run_id is not None and sid is not None) else None
        if (rsha and rsha != head_sha) or _is_internal_code_mower_check(name, app_slug=app_slug, is_check_run=True, verified_workflow_path=wf_path):
            continue
        status, conc = str(run.get("status") or "").lower(), str(run.get("conclusion") or "").lower()
        if status in NON_TERMINAL_CHECK_STATUSES or status != "completed":
            pending_ci = True
        elif conc in FAILING_CHECK_CONCLUSIONS:
            failing.append({"name": name or "check", "conclusion": conc, "html_url": str(run.get("html_url") or ""), "details_url": str(run.get("details_url") or "")})
        elif conc in PASSING_CHECK_CONCLUSIONS:
            is_hk = app_slug == "github-actions" and _INTERNAL_HOUSEKEEPING_CHECK_RE.fullmatch(name.lower()) is not None
            if not is_hk or (run_id is not None and run_id not in snapshot.verified_housekeeping_passing_workflows and run_id in snapshot.verified_non_housekeeping_workflows and (sid is None or snapshot.verified_non_housekeeping_workflows[run_id] in (None, sid))):
                passing_ci = True
        else:
            pending_ci = True
    seen_ctx: set[str] = set()
    for st in snapshot.commit_statuses:
        ctx = str(st.get("context") or "").strip()
        if _is_internal_code_mower_check(ctx, is_check_run=False) or ctx in seen_ctx:
            continue
        seen_ctx.add(ctx)
        state = str(st.get("state") or "").lower()
        if state in {"failure", "error"}:
            failing.append({"name": ctx or "status", "conclusion": state, "html_url": str(st.get("target_url") or "")})
        elif state == "success":
            passing_ci = True
        else:
            pending_ci = True
    return failing, pending_ci, passing_ci


def reconcile_pr_steward_branch_update(
    reconciler: Any,
    snapshot: PullRequestSnapshot,
    confirmed_pr: Mapping[str, Any],
    *,
    repo_mode: str,
    publish_context: str | None,
    snapshot_policy_gen: int,
) -> tuple[str, str | None]:
    """Best-effort fail-closed behind-base PR branch update (('updated'|'ambiguous'|'drifted'|'skipped', observed_head_sha))."""
    policy = snapshot.repo_policy
    slug, pr_number, head_sha = snapshot.repo, snapshot.pr_number, snapshot.head_sha.lower()
    if not reconciler._dry_run and reconciler._state_store is not None and repo_mode == "active" and publish_context == GATE_STATUS_CONTEXT:
        try:
            if reconciler._state_store.get_steward_branch_update_status(slug, pr_number, head_sha=head_sha, now=reconciler._clock()) == "pending":
                return "ambiguous", None
        except (GateStateStoreError, sqlite3.Error):
            return "ambiguous", None
    if (reconciler._dry_run or policy is None or policy.policy_error is not None
            or not bool(getattr(policy, "steward_auto_update_branch", False))
            or reconciler._state_store is None or not reconciler._fetch_comments_metadata
            or repo_mode != "active" or publish_context != GATE_STATUS_CONTEXT
            or reconciler._client.profile.name != "active_pr_ops" or not reconciler._client.profile.allows_pr_ops
            or reconciler._client.token_provider.config.profile.name != "active_pr_ops"
            or reconciler._client.token_provider.config.allow_auto_merge is not True
            or getattr(reconciler._client, "allow_auto_merge", False) is not True
            or reconciler._client.token_provider.is_halted_for(repo=snapshot.repo)):
        return "skipped", None
    snap_branch_tag = _branch_tag_for(reconciler, snapshot.default_branch)

    def _policy_state(expected_branch_tag: str = "", *, live_def: str = "", live_private: bool | None = None) -> str:
        tag = expected_branch_tag or snap_branch_tag
        if reconciler._client.token_provider.is_halted_for(repo=slug):
            return "unverified"
        auto_read = reconciler._is_policy_auto_read_enabled()
        with reconciler._policy_lock:
            if reconciler._policy_generations.get(slug, 0) != snapshot_policy_gen:
                return "changed"
            cur = reconciler._repo_policies.get(slug)
            if cur is not None:
                if cur.policy_error is not None or cur != policy:
                    return "changed"
                if slug in reconciler._pinned_policy_repos:
                    return "current"
                if not isinstance(live_private, bool) or (auto_read and not reconciler._auto_read_privacy_ok(live_private)):
                    return "unverified"
                if reconciler._is_auto_read_expired(reconciler._policy_cached_at.get(slug)) or (tag and reconciler._policy_branches.get(slug) != tag):
                    return "changed"
        if not getattr(reconciler._client, "allow_single_file_config_read", False) or not isinstance(live_private, bool) or (auto_read and not reconciler._auto_read_privacy_ok(live_private)):
            return "unverified"
        branch_arg = live_def or str(snapshot.default_branch or "").strip()
        if not branch_arg:
            return "unverified"
        live_pol: policy_parity.RepoPolicy | None = None
        try:
            fetched = reconciler._client.get_default_branch_policy_text(slug, branch_arg, repo_private=live_private, halt_on_unauthorized=False, allow_retry=False)
            live_pol = None if fetched is None else policy_parity.parse_repo_policy_text(fetched[0])
        except _FATAL_AUTH_ERRORS:
            raise
        except GitHubAPIError as exc:
            if exc.status != 404:
                return "retry" if (isinstance(exc, RateLimitExceededError) or exc.status not in {403, 409, 422}) else "unverified"
        except (GitHubAppAuthError, PermissionProfileError, UnicodeError) as exc:
            return "retry" if isinstance(exc, GitHubAppAuthError) else "unverified"
        except ValueError:
            pass
        if reconciler._client.token_provider.is_halted_for(repo=slug):
            return "unverified"
        if live_pol is None or live_pol.policy_error is not None or live_pol != policy:
            if auto_read:
                try:
                    reconciler.invalidate_repo_policy(slug, auto_read_only=True)
                except (GateStateStoreError, sqlite3.Error):
                    pass
            return "changed"
        with reconciler._policy_lock:
            if reconciler._policy_generations.get(slug, 0) != snapshot_policy_gen:
                return "changed"
            if (cur_after := reconciler._repo_policies.get(slug)) is not None and (cur_after.policy_error is not None or cur_after != policy):
                return "changed"
        return "current"

    owners = policy_parity.merge_decision_authorities(policy.owner_logins, snapshot.owner_logins)
    auth_accounts = policy_parity.effective_decision_authorities(snapshot, owners=owners)

    def _has_recorded_lineage(raw_comments: Sequence[Mapping[str, Any]]) -> bool:
        try:
            hist = pr_ops_parity.lineage_core.History(list(raw_comments))
            auths = pr_ops_parity.lineage_core.Authorities(auth_accounts)
            return any(True for _ in pr_ops_parity.lineage_core.parse_markers(hist, auths))
        except pr_ops_parity.lineage_core.ContractError:
            return True

    snap_lin_ctrl = _lineage_control_fingerprints(snapshot.comments)
    if not _comments_complete(confirmed_pr, snapshot.comments) or _has_recorded_lineage(snapshot.comments):
        return "skipped", None
    has_protected = _has_protected_paths_for_steward(snapshot, confirmed_pr, policy=policy)
    try:
        recent_count, seen_shas = reconciler._state_store.get_steward_branch_update(slug, pr_number)
    except (GateStateStoreError, sqlite3.Error):
        return "ambiguous", None

    snap_labels_norm = frozenset(str(lbl).strip().lower() for lbl in snapshot.labels if str(lbl).strip())
    exp_base_sha = snapshot.base_sha or (str(confirmed_pr["base"].get("sha") or "").strip().lower() if isinstance(confirmed_pr.get("base"), Mapping) else "")
    exp_files_cnt = snapshot.changed_files_count if snapshot.changed_files_count is not None else (confirmed_pr.get("changed_files") if type(confirmed_pr.get("changed_files")) is int else (len(snapshot.changed_files) if snapshot.changed_files is not None else None))

    def _pr_check(pr_obj: Mapping[str, Any] | None, *, check_policy: bool = True, expected_private: bool | None = None) -> str:
        if not isinstance(pr_obj, Mapping):
            return "drifted"
        lh = pr_obj.get("head") if isinstance(pr_obj.get("head"), Mapping) else {}
        lb = pr_obj.get("base") if isinstance(pr_obj.get("base"), Mapping) else {}
        lb_repo = lb.get("repo") if isinstance(lb.get("repo"), Mapping) else {}
        live_def = str(lb_repo.get("default_branch") or "").strip()
        live_priv = lb_repo.get("private") if isinstance(lb_repo.get("private"), bool) else None
        live_tag = _branch_tag_for(reconciler, live_def)
        raw_lbls = pr_obj.get("labels")
        live_labels = frozenset(s.strip().lower() for it in raw_lbls if isinstance(s := (it.get("name") if isinstance(it, Mapping) else it), str) and s.strip()) if isinstance(raw_lbls, (list, tuple)) else None
        live_author = str(pr_obj["user"].get("login") or "").strip().lower() if isinstance(pr_obj.get("user"), Mapping) else ""
        live_base_sha = str(lb.get("sha") or "").strip().lower()
        files_drifted = (exp_files_cnt is not None and (type(pr_obj.get("changed_files")) is not int or pr_obj.get("changed_files") != exp_files_cnt)) or (bool(snapshot.updated_at) and str(pr_obj.get("updated_at") or "") != snapshot.updated_at) or any(pr_obj.get(k) != confirmed_pr.get(k) for k in ("changed_files", "additions", "deletions", "commits", "comments", "updated_at") if k in confirmed_pr)
        if (
            str(pr_obj.get("state") or "").lower() != "open" or bool(pr_obj.get("merged_at"))
            or pr_obj.get("draft") is not False or _is_fork_pr(pr_obj, slug=slug, repo_id=snapshot.repo_id) or files_drifted
            or str(lh.get("sha") or "").strip().lower() != head_sha
            or str(lh.get("ref") or "").strip() != snapshot.head_ref.strip()
            or str(lb.get("ref") or "").strip() != snapshot.base_ref
            or policy_parity._FULL_SHA_RE.fullmatch(exp_base_sha) is None or live_base_sha != exp_base_sha
            or (bool(snapshot.default_branch) and live_def != str(snapshot.default_branch).strip())
            or live_labels != snap_labels_norm
            or (bool(snapshot.author) and live_author != snapshot.author.strip().lower())
        ):
            return "drifted"
        if not check_policy:
            if expected_private is not None and live_priv is not expected_private:
                return "drifted"
            if slug not in reconciler._pinned_policy_repos and (not isinstance(live_priv, bool) or (reconciler._is_policy_auto_read_enabled() and not reconciler._auto_read_privacy_ok(live_priv))):
                return "skipped"
            return "ok"
        pol_state = _policy_state(expected_branch_tag=live_tag, live_def=live_def, live_private=live_priv)
        return "ok" if pol_state == "current" else ("drifted" if pol_state == "changed" else ("retry" if pol_state == "retry" else "skipped"))

    def _plan_for(pr_obj: Mapping[str, Any] | None, *, require_live_default: bool = False) -> StewardBranchUpdatePlan:
        if not isinstance(pr_obj, Mapping):
            return StewardBranchUpdatePlan(False, "pr_not_open")
        lh = pr_obj.get("head") if isinstance(pr_obj.get("head"), Mapping) else {}
        lb = pr_obj.get("base") if isinstance(pr_obj.get("base"), Mapping) else {}
        lb_repo = lb.get("repo") if isinstance(lb.get("repo"), Mapping) else {}
        lsha, lhref, lbref = str(lh.get("sha") or "").strip().lower(), str(lh.get("ref") or "").strip(), str(lb.get("ref") or "").strip()
        live_def = str(lb_repo.get("default_branch") or "").strip()
        snap_def = str(snapshot.default_branch or "").strip()
        exp_def = live_def if require_live_default else (live_def or snap_def)
        def_ok = bool(exp_def) and (not require_live_default or not snap_def or live_def == snap_def)
        base_sha_ok = not snapshot.base_sha or str(lb.get("sha") or "").strip().lower() == snapshot.base_sha
        safe_refs = def_ok and bool(lhref and lbref) and lhref == snapshot.head_ref.strip() and lbref == snapshot.base_ref and lbref == exp_def and base_sha_ok and lhref != lbref and lhref not in {live_def, snap_def}
        return plan_behind_base_update(
            enabled=True, repo_mode=repo_mode,
            is_open=(snapshot.state == "open" and str(pr_obj.get("state") or "").lower() == "open" and not bool(pr_obj.get("merged_at")) and lsha == head_sha and safe_refs),
            is_draft=(snapshot.draft or pr_obj.get("draft") is not False), is_fork=_is_fork_pr(pr_obj, slug=slug, repo_id=snapshot.repo_id),
            mergeable=pr_obj.get("mergeable"), mergeable_state=pr_obj.get("mergeable_state"),
            head_sha=lsha, has_protected_paths=has_protected, recent_update_count=recent_count,
        )

    def _is_unknown_mergeability(pr_obj: Mapping[str, Any] | None, plan: StewardBranchUpdatePlan) -> bool:
        if not isinstance(pr_obj, Mapping) or plan.should_update or recent_count >= 3 or plan.reason not in {"not_mergeable", "not_behind"}:
            return False
        m, ms = pr_obj.get("mergeable"), pr_obj.get("mergeable_state")
        if ms is not None and not isinstance(ms, str):
            return False
        ms_norm = ms.strip().lower() if isinstance(ms, str) else ""
        return (m is None and ms_norm in {"", "unknown", "behind"}) or (m is True and ms_norm in {"", "unknown"})

    if head_sha in seen_shas:
        try:
            return ("ambiguous", None) if reconciler._state_store.get_steward_branch_update_status(slug, pr_number, head_sha=head_sha, now=reconciler._clock()) == "pending" else ("skipped", None)
        except (GateStateStoreError, sqlite3.Error):
            return "ambiguous", None
    conf_plan = _plan_for(confirmed_pr)
    if not conf_plan.should_update:
        return ("retry", None) if _is_unknown_mergeability(confirmed_pr, conf_plan) else ("skipped", None)

    def _finish(sha_val: str, *, mode: str = "release", ttl: float = 60.0) -> None:
        try:
            if mode == "complete":
                reconciler._state_store.complete_steward_branch_update(slug, pr_number, head_sha=sha_val)
            elif mode == "pending":
                reconciler._state_store.mark_steward_branch_update_pending(slug, pr_number, head_sha=sha_val, pending_ttl_seconds=ttl, now=reconciler._clock())
            else:
                reconciler._state_store.release_steward_branch_update(slug, pr_number, head_sha=sha_val, now=reconciler._clock())
        except (GateStateStoreError, sqlite3.Error):
            pass

    try:
        live_pr = reconciler._client.get_pull_request(slug, pr_number, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False)
        if (live_state := _pr_check(live_pr)) != "ok":
            return (live_state, _pr_head_sha(live_pr)) if live_state == "drifted" else (live_state, None)
        live_plan = _plan_for(live_pr, require_live_default=True)
        if live_plan.should_update and live_plan.expected_head_sha:
            tok = reconciler._client.token_provider.mint_auto_merge_token(slug)
            live_repo = (live_pr.get("base") or {}).get("repo") if isinstance(live_pr.get("base"), Mapping) else {}
            live_def_ref = str(live_repo.get("default_branch") or "").strip() if isinstance(live_repo, Mapping) else ""
            live_priv_flag = live_repo.get("private") if isinstance(live_repo, Mapping) and isinstance(live_repo.get("private"), bool) else None
            if (pol_post := _policy_state(expected_branch_tag=_branch_tag_for(reconciler, live_def_ref), live_def=live_def_ref, live_private=live_priv_flag)) != "current":
                return ("drifted", _pr_head_sha(live_pr)) if pol_post == "changed" else ("retry" if pol_post == "retry" else "skipped", None)
            live_comments = reconciler._client.list_issue_comments(slug, pr_number, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False)
            if not _comments_complete(live_pr, live_comments):
                return "skipped", None
            if _has_recorded_lineage(live_comments) or _lineage_control_fingerprints(live_comments) != snap_lin_ctrl:
                return "drifted", None
            post_pr = reconciler._client.get_pull_request(slug, pr_number, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False)
            if (post_state := _pr_check(post_pr, check_policy=False, expected_private=live_priv_flag)) != "ok":
                return (post_state, _pr_head_sha(post_pr)) if post_state == "drifted" else ("skipped", None)
            if not _comments_complete(post_pr, live_comments):
                return "drifted", _pr_head_sha(post_pr)
            post_plan = _plan_for(post_pr, require_live_default=True)
            if not (post_plan.should_update and post_plan.expected_head_sha == live_plan.expected_head_sha):
                return ("retry", None) if _is_unknown_mergeability(post_pr, post_plan) else ("skipped", None)
            put_ttl = max(60.0, float(getattr(reconciler._client, "_timeout_seconds", 30.0)) + float(getattr(reconciler._client, "_max_backoff_seconds", 60.0)) + 15.0)
            if not reconciler._state_store.try_reserve_steward_branch_update(slug, pr_number, head_sha=live_plan.expected_head_sha, max_updates=3, pending_ttl_seconds=put_ttl, now=reconciler._clock()):
                if reconciler._state_store.get_steward_branch_update_status(slug, pr_number, head_sha=live_plan.expected_head_sha, now=reconciler._clock()) == "pending":
                    return "ambiguous", None
                return "skipped", None

            def _after_put_drift(*, complete_on_ok: bool = False) -> tuple[str, str | None]:
                _finish(live_plan.expected_head_sha, mode="pending", ttl=put_ttl)
                try:
                    after_pr = reconciler._client.get_pull_request(slug, pr_number, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False)
                except _FATAL_AUTH_ERRORS:
                    raise
                except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, ValueError, OSError):
                    _finish(live_plan.expected_head_sha, mode="pending")
                    return "ambiguous", None
                if (st := _pr_check(after_pr)) == "drifted":
                    obs = _pr_head_sha(after_pr)
                    _finish(live_plan.expected_head_sha, mode="complete" if (obs is not None and obs != head_sha) else "pending")
                    return "drifted", obs
                if st == "ok" and complete_on_ok:
                    _finish(live_plan.expected_head_sha, mode="complete")
                    return "confirmed", None
                _finish(live_plan.expected_head_sha, mode="pending")
                return "ambiguous", None

            update_attempted = False
            try:
                if reconciler._client.token_provider.is_halted_for(repo=slug):
                    _finish(live_plan.expected_head_sha)
                    return "skipped", None
                with reconciler._policy_lock:
                    if reconciler._policy_generations.get(slug, 0) != snapshot_policy_gen or ((cur_now := reconciler._repo_policies.get(slug)) is not None and (cur_now.policy_error is not None or cur_now != policy)):
                        _finish(live_plan.expected_head_sha)
                        return "drifted", None
                update_attempted = True
                reconciler._client.update_pr_branch(slug, pr_number, expected_head_sha=live_plan.expected_head_sha, token_override=tok)
                _finish(live_plan.expected_head_sha, mode="pending")
                return "updated", None
            except (RateLimitExceededError, GitHubAppRateLimitError):
                _finish(live_plan.expected_head_sha)
                raise
            except GitHubAPIError as exc:
                if not update_attempted or exc.status in {401, 429}:
                    _finish(live_plan.expected_head_sha)
                    raise
                if exc.status == 403:
                    _finish(live_plan.expected_head_sha, mode="complete")
                    raise
                if (res := _after_put_drift(complete_on_ok=exc.status in {404, 409, 422}))[0] == "confirmed":
                    raise
                return res
            except _FATAL_AUTH_ERRORS:
                if not update_attempted:
                    _finish(live_plan.expected_head_sha)
                raise
            except (PermissionProfileError, ValueError):
                _finish(live_plan.expected_head_sha)
                raise
            except (GitHubAppAuthError, OSError):
                if not update_attempted:
                    _finish(live_plan.expected_head_sha)
                    raise
                return _after_put_drift()
        return ("retry", None) if _is_unknown_mergeability(live_pr, live_plan) else ("skipped", None)
    except _FATAL_AUTH_ERRORS:
        raise
    except (GateStateStoreError, sqlite3.Error) as exc:
        LOGGER.warning("PR steward branch update store error for %s#%d (%s)", slug, pr_number, type(exc).__name__)
        return "ambiguous", None
    except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, ValueError, OSError) as exc:
        LOGGER.warning("PR steward branch update skipped for %s#%d (%s)", slug, pr_number, type(exc).__name__)
        if isinstance(exc, (GitHubAppAuthError, OSError)) or (isinstance(exc, GitHubAPIError) and (isinstance(exc, RateLimitExceededError) or exc.status not in {403, 404, 409, 422})):
            return "retry", None
    return "skipped", None


def reconcile_pr_steward_ci_comments(
    reconciler: Any,
    snapshot: PullRequestSnapshot,
    confirmed_pr: Mapping[str, Any],
    *,
    repo_mode: str,
    publish_context: str | None,
    snapshot_policy_gen: int,
    resolved_labels: Sequence[str] | None = None,
    resolved_builder: str | None = "",
    snapshot_started_at: float | None = None,
) -> str:
    """Best-effort fail-closed rolling PR steward comment driven purely by snapshot CI."""
    policy = snapshot.repo_policy
    if (reconciler._dry_run or policy is None or policy.policy_error is not None
            or not bool(getattr(policy, "steward_surface_ci_failures", False))
            or repo_mode != "active" or publish_context != GATE_STATUS_CONTEXT or not reconciler._fetch_comments_metadata
            or reconciler._client.profile.name != "active_pr_ops" or not reconciler._client.profile.allows_pr_ops
            or reconciler._client.token_provider.config.profile.name != "active_pr_ops"
            or reconciler._client.token_provider.is_halted_for(repo=snapshot.repo)):
        return "skipped"
    slug, pr_number, head_sha = snapshot.repo, snapshot.pr_number, snapshot.head_sha.lower()
    snap_branch_tag = _branch_tag_for(reconciler, snapshot.default_branch)

    def _policy_current(expected_branch_tag: str = "", *, live_def: str = "", live_private: bool | None = None) -> bool:
        tag = expected_branch_tag or snap_branch_tag
        if reconciler._client.token_provider.is_halted_for(repo=slug):
            return False
        with reconciler._policy_lock:
            if reconciler._policy_generations.get(slug, 0) != snapshot_policy_gen:
                return False
            cur = reconciler._repo_policies.get(slug)
            if cur is not None:
                if cur.policy_error is not None or cur != policy:
                    return False
                if slug not in reconciler._pinned_policy_repos:
                    if not isinstance(live_private, bool) or not reconciler._auto_read_privacy_ok(live_private) or reconciler._is_auto_read_expired(reconciler._policy_cached_at.get(slug)):
                        return False
                    if tag and reconciler._policy_branches.get(slug) != tag:
                        return False
                return True
        if reconciler._is_policy_auto_read_enabled() or not getattr(reconciler._client, "allow_single_file_config_read", False) or not isinstance(live_private, bool):
            return False
        branch_arg = live_def or str(snapshot.default_branch or "").strip()
        if not branch_arg:
            return False
        try:
            fetched = reconciler._client.get_default_branch_policy_text(slug, branch_arg, repo_private=live_private, halt_on_unauthorized=False, allow_retry=False)
            if fetched is None:
                return False
            live_pol = policy_parity.parse_repo_policy_text(fetched[0])
        except _FATAL_AUTH_ERRORS:
            raise
        except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, ValueError, UnicodeError):
            return False
        if reconciler._client.token_provider.is_halted_for(repo=slug):
            return False
        with reconciler._policy_lock:
            if reconciler._policy_generations.get(slug, 0) != snapshot_policy_gen:
                return False
            if (cur_after := reconciler._repo_policies.get(slug)) is not None and (cur_after.policy_error is not None or cur_after != policy):
                return False
        return live_pol.policy_error is None and live_pol == policy

    bot = (snapshot.app_bot_login or reconciler._client.status_creator_login or "").strip().lower()
    if not bot or _is_fork_pr(confirmed_pr, slug=slug, repo_id=snapshot.repo_id) or confirmed_pr.get("draft") is not False:
        return "skipped"
    failing, pending_ci, passing_ci = reconciler._summarize_snapshot_ci_for_steward(snapshot)

    existing = _find_steward_comment(snapshot.comments, bot_login=bot)
    cfg = policy.pr_ops_config if isinstance(policy.pr_ops_config, Mapping) else {}
    ident = cfg.get("builder_identity") if isinstance(cfg.get("builder_identity"), Mapping) else {}
    cfg_lbls = ident.get("labels") if isinstance(ident.get("labels"), Mapping) else {}
    mapped_keys = {k.strip().lower() for k in cfg_lbls if isinstance(k, str)}
    eff_labels = resolved_labels if resolved_labels is not None else snapshot.labels

    def _builder_label_set(raw_items: Sequence[Any]) -> frozenset[str]:
        names = [s.strip().lower() for it in raw_items if isinstance(s := (it.get("name") if isinstance(it, Mapping) else it), str) and s.strip()]
        return frozenset(n for n in names if n.startswith("builder:") or n in mapped_keys)

    exp_builder_labels = _builder_label_set(eff_labels)

    def _resolve_mention() -> str | None:
        raw_m = ident.get("fix_round_mentions") if isinstance(ident.get("fix_round_mentions"), Mapping) else None
        exp_c = confirmed_pr.get("commits")
        if resolved_builder is None or not isinstance(raw_m, Mapping) or type(exp_c) is not int or exp_c < 1:
            return None
        if resolved_builder.strip():
            raw_cands = [resolved_builder.strip().lower()]
        else:
            try:
                commits = reconciler._client.list_pull_commits(slug, pr_number, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False)
                shas = [s for row in commits if isinstance(row, Mapping) and policy_parity._FULL_SHA_RE.fullmatch(s := str(row.get("sha") or "").strip().lower())]
                if (len(commits) != exp_c or len(shas) != exp_c or len(set(shas)) != exp_c or shas[-1] != head_sha
                        or any(not isinstance(row, Mapping) or not isinstance(row.get("commit"), Mapping) or not isinstance(row["commit"].get("message"), str) for row in commits)):
                    return None
                _, lin = pr_ops_parity.lib.lineage_decision(
                    pr_ops_parity.lineage_core.Target(slug, pr_number, snapshot.head_ref, head_sha), pr_ops_parity.lib.lineage_identity(cfg),
                    pr_ops_parity.lineage_core.Authorities(policy_parity.effective_decision_authorities(snapshot, owners=policy_parity.merge_decision_authorities(policy.owner_logins, snapshot.owner_logins))),
                    pr_ops_parity.lineage_core.History(list(snapshot.comments)), author=snapshot.author, labels=tuple(eff_labels),
                    commit_messages=tuple(row["commit"]["message"] for row in commits),
                    commit_authors=tuple(_verified_external_bot_commit_author(row) if _verified_external_bot_pr_author(confirmed_pr) is not None else None for row in commits),
                )
            except _FATAL_AUTH_ERRORS:
                raise
            except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, ValueError, KeyError, TypeError, pr_ops_parity.lineage_core.ContractError):
                return None
            if lin.status != "ready":
                return None
            if lin.current_writer:
                raw_cands = [lin.current_writer.strip().lower()]
            else:
                present_l = {str(lbl).strip().lower() for lbl in eff_labels}
                unmapped = tuple(lbl for lbl in eff_labels if str(lbl).strip().lower() not in mapped_keys)
                raw_cands = [str(v).strip().lower() for k, v in cfg_lbls.items() if isinstance(k, str) and isinstance(v, str) and k.strip().lower() in present_l] + list(_builder_vendors(unmapped)) + [c.strip().lower() for c in lin.contributors if isinstance(c, str) and c.strip()]
        canon_builders = {vendor_families.canonicalize_lane_alias(c) for c in raw_cands if c}
        if not (len(canon_builders) == 1 and "" not in canon_builders and not (canon_builders & _NON_AGENT_BUILDER_LANES)):
            return None
        b_canon = next(iter(canon_builders))
        canon_hits = {v.strip() for k, v in raw_m.items() if isinstance(k, str) and isinstance(v, str) and vendor_families.canonicalize_lane_alias(k) == b_canon}
        return hit if len(canon_hits) == 1 and (hit := next(iter(canon_hits))) else None

    key = (slug, pr_number)
    has_persisted_cid, store_read_failed = False, False
    if existing is None and not failing and not pending_ci and passing_ci and reconciler._state_store is not None:
        try:
            has_persisted_cid = reconciler._state_store.get_steward_ci_comment_id(slug, pr_number) is not None
        except (GateStateStoreError, sqlite3.Error):
            has_persisted_cid, store_read_failed = False, True
    snap_ts = reconciler._clock() if snapshot_started_at is None else snapshot_started_at

    def _record_observed() -> None:
        if reconciler._state_store is not None:
            try:
                reconciler._state_store.record_steward_ci_observed(slug, pr_number, observed_at=snap_ts)
            except (GateStateStoreError, sqlite3.Error):
                pass

    def _needs_retry_after_noop(*, expect_absent: bool = False) -> bool:
        with reconciler._steward_comment_lock:
            if key in reconciler._steward_comment_inflight:
                return True
        if reconciler._state_store is not None:
            try:
                cid_now, active_now, fin_at = reconciler._state_store.get_steward_ci_comment_state(slug, pr_number, now=reconciler._clock())
            except (GateStateStoreError, sqlite3.Error):
                return True
            return active_now or fin_at > snap_ts or (expect_absent and cid_now is not None)
        return False

    mention = _resolve_mention() if failing else None
    if failing:
        target_body = format_steward_ci_comment(pr_number=pr_number, head_sha=head_sha, failing_checks=failing, builder_mention=mention, resolved=False)
    elif not pending_ci and passing_ci and (existing is not None or has_persisted_cid):
        target_body = format_steward_ci_comment(pr_number=pr_number, head_sha=head_sha, failing_checks=(), resolved=True)
    else:
        _record_observed()
        return "retry" if (not pending_ci and passing_ci and (store_read_failed or _needs_retry_after_noop(expect_absent=True))) else "done"
    if existing is not None and existing[1] == target_body:
        _record_observed()
        return "retry" if _needs_retry_after_noop() else "done"

    def _live_head_current() -> bool:
        try:
            cur_pr = reconciler._client.get_pull_request(slug, pr_number, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False)
        except _FATAL_AUTH_ERRORS:
            raise
        except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, ValueError):
            return False
        if not isinstance(cur_pr, Mapping):
            return False
        cb = cur_pr.get("base") if isinstance(cur_pr.get("base"), Mapping) else {}
        cb_repo = cb.get("repo") if isinstance(cb.get("repo"), Mapping) else {}
        live_base_ref, live_def = str(cb.get("ref") or "").strip(), str(cb_repo.get("default_branch") or "").strip()
        live_priv = cb_repo.get("private") if isinstance(cb_repo.get("private"), bool) else None
        live_tag = _branch_tag_for(reconciler, live_def)
        raw_live_labels = cur_pr.get("labels")
        return (
            bool(live_tag) and (not snap_branch_tag or live_tag == snap_branch_tag)
            and _policy_current(expected_branch_tag=live_tag, live_def=live_def, live_private=live_priv)
            and str(cur_pr.get("state") or "").lower() == "open" and cur_pr.get("draft") is False and not _is_fork_pr(cur_pr, slug=slug, repo_id=snapshot.repo_id)
            and bool(live_base_ref) and live_base_ref == snapshot.base_ref
            and isinstance(ch := cur_pr.get("head"), Mapping) and str(ch.get("sha") or "").strip().lower() == head_sha and str(ch.get("ref") or "").strip() == snapshot.head_ref
            and isinstance(raw_live_labels, (list, tuple)) and _builder_label_set(raw_live_labels) == exp_builder_labels
            and str((cur_pr.get("user") or {}).get("login") if isinstance(cur_pr.get("user"), Mapping) else "").strip().lower() == snapshot.author.strip().lower()
            and (mention is None or (type(cur_pr.get("commits")) is int and type(confirmed_pr.get("commits")) is int and cur_pr["commits"] == confirmed_pr["commits"]))
        )

    claimed_local, local_holder_ts, claim_tok, created_cid, clear_cid, wrote_comment, head_verified = False, None, None, None, False, False, False
    with reconciler._steward_comment_lock:
        if key not in reconciler._steward_comment_inflight:
            reconciler._steward_comment_inflight[key] = snap_ts
            claimed_local = True
        else:
            local_holder_ts = reconciler._steward_comment_inflight[key]
    if not claimed_local:
        if local_holder_ts is not None and snap_ts < local_holder_ts:
            return "done"
        if _live_head_current():
            _record_observed()
            with reconciler._steward_comment_lock:
                if key in reconciler._steward_comment_inflight and snap_ts > reconciler._steward_comment_inflight[key]:
                    reconciler._steward_comment_inflight[key] = snap_ts
        return "retry"
    result, before_patch_aborted = "retry", False
    try:
        persisted_cid, claim_status = None, "claimed"
        if reconciler._state_store is not None:
            claim_tok, persisted_cid, claim_status = reconciler._state_store.try_claim_steward_ci_comment(slug, pr_number, min_snapshot_ts=snap_ts, now=reconciler._clock())
        if reconciler._state_store is not None and claim_tok is None:
            if claim_status == "stale":
                result = "done"
                return result
            if _live_head_current():
                _record_observed()
            return result

        def _claim_live() -> bool:
            with reconciler._steward_comment_lock:
                if reconciler._steward_comment_inflight.get(key) != snap_ts:
                    return False
            return _live_head_current() and (reconciler._state_store is None or (claim_tok is not None and reconciler._state_store.verify_steward_ci_comment_claim(slug, pr_number, claim_tok, now=reconciler._clock())))

        if not _claim_live():
            return result
        head_verified = True
        live_existing: tuple[int, str] | None = None
        live_comments: list[dict[str, Any]] | None = None
        list_ok = False
        try:
            live_comments = reconciler._client.list_issue_comments(slug, pr_number, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False)
            live_existing = _find_steward_comment(live_comments, bot_login=bot)
            list_ok = True
        except GitHubAPIError:
            if persisted_cid is None and existing is None:
                raise
        if live_existing is None:
            for fallback_cid in dict.fromkeys(cid for cid in (persisted_cid, existing[0] if existing is not None else None) if cid is not None):
                try:
                    cm = reconciler._client.get_issue_comment(slug, fallback_cid, halt_on_unauthorized=False, allow_retry=False)
                except GitHubAPIError as exc:
                    if exc.status not in {404, 410}:
                        raise
                    cm = None
                cm_ok = isinstance(cm, Mapping) and isinstance(cm.get("issue_url"), str) and cm["issue_url"].strip().lower().rstrip("/").endswith(f"/repos/{slug}/issues/{pr_number}")
                if (found := _find_steward_comment((cm,), bot_login=bot) if cm_ok else None) is not None:
                    live_existing = found
                    break
                if fallback_cid == persisted_cid:
                    clear_cid = True
        if mention is not None:
            if not list_ok or live_comments is None:
                return result
            if _lineage_control_fingerprints(live_comments) != _lineage_control_fingerprints(snapshot.comments):
                head_verified = False
                return result
        if live_existing is not None:
            created_cid = live_existing[0]
            if live_existing[1] != target_body:
                def _before_patch() -> bool:
                    nonlocal before_patch_aborted
                    if _claim_live():
                        return True
                    before_patch_aborted = True
                    return False

                try:
                    reconciler._client.update_managed_issue_comment(slug, live_existing[0], target_body, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False, before_patch=_before_patch)
                    wrote_comment, result = True, "written"
                except GitHubAPIError as exc:
                    if exc.status not in {404, 410}:
                        raise
                    created_cid, clear_cid = None, True
                    if not failing:
                        result = "done"
            else:
                wrote_comment, result = True, "written"
        elif failing and list_ok and _claim_live():
            posted = reconciler._client.post_managed_issue_comment(slug, pr_number, target_body, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False)
            wrote_comment, result = True, "written"
            if isinstance(posted, Mapping) and type(pcid := posted.get("id")) is int and pcid > 0:
                created_cid, clear_cid = pcid, False
        elif not failing and list_ok:
            result = "done"
        return result
    except _FATAL_AUTH_ERRORS:
        raise
    except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, GateStateStoreError, sqlite3.Error, ValueError) as exc:
        LOGGER.warning("PR steward CI comment skipped for %s#%d (%s)", slug, pr_number, type(exc).__name__)
        is_transient = (
            (isinstance(exc, PermissionProfileError) and before_patch_aborted)
            or isinstance(exc, (GitHubAppAuthError, GateStateStoreError, sqlite3.Error))
            or (isinstance(exc, GitHubAPIError) and (isinstance(exc, RateLimitExceededError) or exc.status not in {403, 404, 409, 422}))
        )
        return "retry" if is_transient else "done"
    finally:
        if reconciler._state_store is not None and claim_tok is not None:
            try:
                reconciler._state_store.finish_steward_ci_comment(slug, pr_number, claim_tok, comment_id=created_cid, clear_comment_id=(clear_cid and created_cid is None), wrote_comment=wrote_comment, now=reconciler._clock())
            except (GateStateStoreError, sqlite3.Error):
                pass
        if head_verified and not wrote_comment:
            _record_observed()
        with reconciler._steward_comment_lock:
            reconciler._steward_comment_inflight.pop(key, None)


def maybe_auto_merge_pr(
    reconciler: Any,
    snapshot: PullRequestSnapshot,
    confirmed_pr: Mapping[str, Any],
    *,
    effective_verdict: GateVerdict,
    publish_result: StatusPublishResult,
    repo_mode: str,
    publish_context: str | None,
    snapshot_policy_gen: int,
) -> bool:
    """Strictly fail-closed opt-in squash auto-merge for clean, non-protected PRs."""
    slug, profile = snapshot.repo, reconciler._client.profile
    if (effective_verdict.state != "success" or publish_context != GATE_STATUS_CONTEXT
            or publish_result.state != "success" or publish_result.context != GATE_STATUS_CONTEXT
            or publish_result.action not in {"published", "skipped_unchanged"}
            or repo_mode != "active" or profile.name != "active_pr_ops" or not profile.allows_pr_ops
            or reconciler._client.token_provider.config.profile.name != "active_pr_ops"
            or reconciler._client.token_provider.config.allow_auto_merge is not True
            or getattr(reconciler._client, "allow_auto_merge", False) is not True
            or reconciler._client.token_provider.is_halted_for(repo=slug)):
        return False
    policy = snapshot.repo_policy
    auto_merge = getattr(policy, "auto_merge", None) if policy is not None else None
    if policy is None or policy.policy_error is not None or auto_merge is None or auto_merge.enabled is not True or auto_merge.method != "squash":
        return False
    if snapshot.draft or snapshot.state != "open" or snapshot.owner_changes_requested or bool(confirmed_pr.get("draft", False)) or bool(confirmed_pr.get("merged_at")):
        return False
    cfg = policy.pr_ops_config if isinstance(policy.pr_ops_config, Mapping) else {}
    surface = cfg.get("owner_surface") if isinstance(cfg.get("owner_surface"), Mapping) else {}
    owner_holds = {"needs-owner", "owner-sitting", "owner-decision", *(str(s).strip().lower() for s in pr_ops_parity._owner_surface_labels(cfg) if str(s).strip()), *(str(surface.get(k) or "").strip().lower() for k in ("needs_owner_label", "owner_decision_label", "owner_sitting_label") if str(surface.get(k) or "").strip())}
    def _resolve_labels_and_builder(lbls: Sequence[str]) -> str | None:
        lowered = [str(lbl).strip().lower() for lbl in lbls]
        if any(lo in owner_holds or lo.endswith(("-audit-blocked", "-review-blocked")) for lo in lowered):
            return None
        if auto_merge.require_label is not None and auto_merge.require_label.lower() not in lowered:
            return None
        raw_b = [lbl for lbl in lbls if str(lbl).strip().lower().startswith("builder:")]
        raw_tokens = {str(lbl).split(":", 1)[1].strip().lower() for lbl in raw_b}
        if not raw_b or len(raw_tokens) != 1:
            return None
        tok = next(iter(raw_tokens))
        norm = _normalize_audit_lane(tok)
        if norm == pr_ops_parity.lineage_core.EXTERNAL_BOT_LANE and not snapshot.external_bot_verified:
            return None
        return tok if (_SAFE_BUILDER_TOKEN_RE.fullmatch(tok) and norm in RECOGNIZED_BUILDER_LANES) else None
    builder_token = _resolve_labels_and_builder(snapshot.labels)
    if builder_token is None or snapshot.changed_files is None or snapshot.changed_files_incomplete:
        return False
    norm_files = [e for raw in snapshot.changed_files if (e := _normalize_changed_file_entry(raw)) is not None]
    if len(norm_files) != len(snapshot.changed_files) or snapshot.changed_files_count not in (None, len(norm_files)):
        return False
    changed_paths = [p for e in norm_files for p in ((e.filename, e.previous_filename) if e.previous_filename else (e.filename,)) if p]
    eff_protected = tuple(dict.fromkeys((*DEFAULT_PROTECTED_PATH_PREFIXES, *policy_parity.cm_config.DEFAULT_PROTECTED_PATHS, *_AUTO_MERGE_GATE_PROTECTED_PATHS, *policy.protected_paths)))
    try:
        if policy_parity.cm_config.matched_protected_paths(changed_paths, eff_protected):
            return False
        if snapshot.owner_logins and _has_owner_changes_requested(reconciler._client.list_pull_reviews(slug, snapshot.pr_number), owner_logins=snapshot.owner_logins):
            return False
        live_pr = reconciler._client.get_pull_request(slug, snapshot.pr_number)
    except _FATAL_AUTH_ERRORS:
        raise
    except (GitHubAPIError, GitHubAppAuthError, ValueError):
        return False
    if not isinstance(live_pr, Mapping) or str(live_pr.get("state") or "").lower() != "open" or bool(live_pr.get("draft", False)) or bool(live_pr.get("merged_at")):
        return False
    if snapshot.updated_at and (live_upd := str(live_pr.get("updated_at") or "")) and live_upd != snapshot.updated_at:
        return False
    live_head = live_pr.get("head") if isinstance(live_pr.get("head"), Mapping) else {}
    live_base = live_pr.get("base") if isinstance(live_pr.get("base"), Mapping) else {}
    live_head_repo = live_head.get("repo") if isinstance(live_head.get("repo"), Mapping) else None
    if (str(live_head.get("sha") or "").lower() != snapshot.head_sha
            or str(live_head.get("ref") or "").strip() != snapshot.head_ref.strip()
            or str(live_base.get("ref") or "") != snapshot.base_ref
            or (snapshot.base_sha and str(live_base.get("sha") or "").lower() != snapshot.base_sha)
            or not isinstance(live_head_repo, Mapping)
            or str(live_head_repo.get("full_name") or "").strip().lower() != slug
            or (snapshot.repo_id is not None and type(live_head_repo.get("id")) is int and live_head_repo["id"] != snapshot.repo_id)
            or live_pr.get("mergeable") is not True
            or str(live_pr.get("mergeable_state") or "").strip().lower() != "clean"):
        return False
    live_labels = tuple(str(it.get("name") or "") for it in (live_pr.get("labels") or ()) if isinstance(it, Mapping) and it.get("name"))
    if _resolve_labels_and_builder(live_labels) != builder_token:
        return False
    _needs_audit = lambda ls: {str(x).strip().lower() for x in ls if str(x).strip().lower().startswith("needs-") and str(x).strip().lower().endswith(("-audit", "-review"))}  # noqa: E731
    if not _needs_audit(live_labels).issubset(_needs_audit(snapshot.labels)):
        return False
    with reconciler._policy_lock:
        if reconciler._policy_generations.get(slug, 0) != snapshot_policy_gen:
            return False
    pr_title = " ".join(str(live_pr.get("title") or confirmed_pr.get("title") or "").splitlines()).strip() or f"PR #{snapshot.pr_number}"
    commit_msg = (
        "Auto-merged by Code Mower Cloud Gate."
        if _normalize_audit_lane(builder_token) == pr_ops_parity.lineage_core.EXTERNAL_BOT_LANE
        else f"Auto-merged by Code Mower Cloud Gate.\n\nCODE_MOWER_BUILDER:{builder_token}"
    )
    try:
        res = reconciler._client.merge_pull_request(
            slug, snapshot.pr_number, sha=snapshot.head_sha,
            commit_title=f"{pr_title} (#{snapshot.pr_number})",
            commit_message=commit_msg,
            merge_method="squash",
        )
    except _FATAL_AUTH_ERRORS:
        raise
    except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, ValueError):
        return False
    if not isinstance(res, Mapping) or res.get("merged") is not True:
        return False
    conf_base = confirmed_pr.get("base") if isinstance(confirmed_pr.get("base"), Mapping) else {}
    conf_repo = conf_base.get("repo") if isinstance(conf_base.get("repo"), Mapping) else {}
    merge_repo_id = snapshot.repo_id if type(snapshot.repo_id) is int and snapshot.repo_id > 0 else conf_repo.get("id")
    reconciler._emit_pr_lifecycle(
        slug=slug,
        pr_number=snapshot.pr_number,
        pr_state="merged",
        repository_id=merge_repo_id,
        pr_title=snapshot.pr_title,
        builder_vendor=_resolve_builder_vendor(snapshot.labels, external_bot_verified=snapshot.external_bot_verified),
        p2_round=effective_verdict.p2_round,
        p2_round_limit=(snapshot.repo_policy.p2_round_limit if snapshot.repo_policy is not None and snapshot.repo_policy.policy_error is None else None),
    )
    # Head branch cleanup is intentionally delegated to GitHub's atomic
    # "Automatically delete head branches" repo setting because DELETE /git/refs
    # has no compare-and-delete precondition and cannot atomically guard against
    # concurrent pushes or stacked PRs.
    return True
