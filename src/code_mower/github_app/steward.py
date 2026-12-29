"""Fail-closed PR stewarding planners, CI summarization, comment formatting, and opt-in auto-merge."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .. import audit_publication as publication

if TYPE_CHECKING:
    from .client import StatusPublishResult
    from .models import GateVerdict, PullRequestSnapshot

STEWARD_CI_COMMENT_MARKER = "<!-- CODE_MOWER_STEWARD_CI -->"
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


def _reconciler_mod() -> Any:
    from . import reconciler as rec_mod

    return rec_mod


def summarize_snapshot_ci_for_steward(snapshot: PullRequestSnapshot) -> tuple[list[dict[str, str]], bool, bool]:
    """Summarize snapshot check runs and commit statuses with exact gate semantics."""
    rec_mod = _reconciler_mod()
    slug, head_sha = snapshot.repo, snapshot.head_sha.lower()
    failing: list[dict[str, str]] = []
    pending_ci = passing_ci = False
    for run in snapshot.check_runs:
        name = str(run.get("name") or "").strip()
        app_slug = str(run["app"].get("slug") or "").strip().lower() if isinstance(run.get("app"), Mapping) else None
        run_id = rec_mod._extract_actions_run_id(run, slug) if app_slug == "github-actions" else None
        raw_sid = run["check_suite"].get("id") if isinstance(run.get("check_suite"), Mapping) else None
        sid = raw_sid if type(raw_sid) is int and raw_sid > 0 else None
        rsha = str(run.get("head_sha") or "").strip().lower()
        wf_path = snapshot.verified_check_workflows.get((run_id, sid)) if (run_id is not None and sid is not None) else None
        if (rsha and rsha != head_sha) or rec_mod._is_internal_code_mower_check(name, app_slug=app_slug, is_check_run=True, verified_workflow_path=wf_path):
            continue
        status, conc = str(run.get("status") or "").lower(), str(run.get("conclusion") or "").lower()
        if status in rec_mod.NON_TERMINAL_CHECK_STATUSES or status != "completed":
            pending_ci = True
        elif conc in rec_mod.FAILING_CHECK_CONCLUSIONS:
            failing.append({"name": name or "check", "conclusion": conc, "html_url": str(run.get("html_url") or ""), "details_url": str(run.get("details_url") or "")})
        elif conc in rec_mod.PASSING_CHECK_CONCLUSIONS:
            is_hk = app_slug == "github-actions" and rec_mod._INTERNAL_HOUSEKEEPING_CHECK_RE.fullmatch(name.lower()) is not None
            if not is_hk or (run_id is not None and run_id not in snapshot.verified_housekeeping_passing_workflows and run_id in snapshot.verified_non_housekeeping_workflows and (sid is None or snapshot.verified_non_housekeeping_workflows[run_id] in (None, sid))):
                passing_ci = True
        else:
            pending_ci = True
    seen_ctx: set[str] = set()
    for st in snapshot.commit_statuses:
        ctx = str(st.get("context") or "").strip()
        if rec_mod._is_internal_code_mower_check(ctx, is_check_run=False) or ctx in seen_ctx:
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
    rec_mod = _reconciler_mod()
    slug, profile = snapshot.repo, reconciler._client.profile
    if (effective_verdict.state != "success" or publish_context != rec_mod.GATE_STATUS_CONTEXT
            or publish_result.state != "success" or publish_result.context != rec_mod.GATE_STATUS_CONTEXT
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
    owner_holds = {"needs-owner", "owner-sitting", "owner-decision", *(str(s).strip().lower() for s in rec_mod.pr_ops_parity._owner_surface_labels(cfg) if str(s).strip()), *(str(surface.get(k) or "").strip().lower() for k in ("needs_owner_label", "owner_decision_label", "owner_sitting_label") if str(surface.get(k) or "").strip())}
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
        norm = rec_mod._normalize_audit_lane(tok)
        if norm == rec_mod.pr_ops_parity.lineage_core.EXTERNAL_BOT_LANE and not snapshot.external_bot_verified:
            return None
        return tok if (rec_mod._SAFE_BUILDER_TOKEN_RE.fullmatch(tok) and norm in rec_mod.RECOGNIZED_BUILDER_LANES) else None
    builder_token = _resolve_labels_and_builder(snapshot.labels)
    if builder_token is None or snapshot.changed_files is None or snapshot.changed_files_incomplete:
        return False
    norm_files = [e for raw in snapshot.changed_files if (e := rec_mod._normalize_changed_file_entry(raw)) is not None]
    if len(norm_files) != len(snapshot.changed_files) or snapshot.changed_files_count not in (None, len(norm_files)):
        return False
    changed_paths = [p for e in norm_files for p in ((e.filename, e.previous_filename) if e.previous_filename else (e.filename,)) if p]
    eff_protected = tuple(dict.fromkeys((*rec_mod.DEFAULT_PROTECTED_PATH_PREFIXES, *rec_mod.policy_parity.cm_config.DEFAULT_PROTECTED_PATHS, *rec_mod._AUTO_MERGE_GATE_PROTECTED_PATHS, *policy.protected_paths)))
    try:
        if rec_mod.policy_parity.cm_config.matched_protected_paths(changed_paths, eff_protected):
            return False
        if snapshot.owner_logins and rec_mod._has_owner_changes_requested(reconciler._client.list_pull_reviews(slug, snapshot.pr_number), owner_logins=snapshot.owner_logins):
            return False
        live_pr = reconciler._client.get_pull_request(slug, snapshot.pr_number)
    except rec_mod._FATAL_AUTH_ERRORS:
        raise
    except (rec_mod.GitHubAPIError, rec_mod.GitHubAppAuthError, ValueError):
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
        if rec_mod._normalize_audit_lane(builder_token) == rec_mod.pr_ops_parity.lineage_core.EXTERNAL_BOT_LANE
        else f"Auto-merged by Code Mower Cloud Gate.\n\nCODE_MOWER_BUILDER:{builder_token}"
    )
    try:
        res = reconciler._client.merge_pull_request(
            slug, snapshot.pr_number, sha=snapshot.head_sha,
            commit_title=f"{pr_title} (#{snapshot.pr_number})",
            commit_message=commit_msg,
            merge_method="squash",
        )
    except rec_mod._FATAL_AUTH_ERRORS:
        raise
    except (rec_mod.GitHubAPIError, rec_mod.GitHubAppAuthError, rec_mod.PermissionProfileError, ValueError):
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
        builder_vendor=rec_mod._resolve_builder_vendor(snapshot.labels, external_bot_verified=snapshot.external_bot_verified),
        p2_round=effective_verdict.p2_round,
        p2_round_limit=(snapshot.repo_policy.p2_round_limit if snapshot.repo_policy is not None and snapshot.repo_policy.policy_error is None else None),
    )
    # Head branch cleanup is intentionally delegated to GitHub's atomic
    # "Automatically delete head branches" repo setting because DELETE /git/refs
    # has no compare-and-delete precondition and cannot atomically guard against
    # concurrent pushes or stacked PRs.
    return True
