"""Gate-decision and P2-cap follow-up helpers for GitHub App reconciliation.

Covers protected-path matching, test-integrity guards, advisory PR budget
evaluation, deterministic shared-``HEAD`` verdict aggregation, and P2-cap
graduation / follow-up evaluation and orchestration.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

from .. import p2_cap, p2_graduation, pr_budget, vendor_families
from . import policy_parity, pr_ops_parity
from .auth import GitHubAppAuthError
from .client import GitHubAPIError
from .models import (
    ChangedFileMetadata,
    GateVerdict,
    PullRequestSnapshot,
    _HeadMoved,
    _normalize_changed_file_entry,
)
from .profiles import GATE_STATUS_CONTEXT, PermissionProfileError
from .runtime import _FATAL_AUTH_ERRORS, _RefCountedLock
from .state_store import GateStateStoreError

LOGGER = logging.getLogger("code_mower.github_app.reconciler")

_P2_FOLLOWUP_PR_LOCKS_GUARD, _P2_FOLLOWUP_PR_LOCKS = threading.Lock(), {}


@contextmanager
def _p2_followup_pr_lock(slug: str, pr_number: int) -> Iterator[None]:
    key = (slug, pr_number)
    with _P2_FOLLOWUP_PR_LOCKS_GUARD:
        entry = _P2_FOLLOWUP_PR_LOCKS.setdefault(key, _RefCountedLock())
        entry.waiters += 1
    entry.lock.acquire()
    try:
        yield
    finally:
        entry.lock.release()
        with _P2_FOLLOWUP_PR_LOCKS_GUARD:
            entry.waiters -= 1
            if entry.waiters == 0 and _P2_FOLLOWUP_PR_LOCKS.get(key) is entry:
                del _P2_FOLLOWUP_PR_LOCKS[key]

DEFAULT_PROTECTED_PATH_PREFIXES: tuple[str, ...] = (
    ".github/workflows/",
    ".github/CODEOWNERS",
    "CODEOWNERS",
    ".code-mower/",
)


def _matches_protected_path(filename: str, prefixes: Sequence[str]) -> bool:
    normalized = filename.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/").lower()
    if not normalized:
        return False
    for raw_prefix in prefixes:
        prefix = str(raw_prefix or "").replace("\\", "/")
        while prefix.startswith("./"):
            prefix = prefix[2:]
        prefix = prefix.lstrip("/").lower()
        if not prefix:
            continue
        if prefix.endswith("/"):
            if normalized == prefix[:-1] or normalized.startswith(prefix):
                return True
        elif normalized == prefix or normalized.startswith(prefix + "/"):
            return True
    return False


def _is_test_file_path(filename: str) -> bool:
    normalized = filename.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/").lower()
    if not normalized:
        return False
    if (
        normalized.startswith("tests/")
        or "/tests/" in normalized
        or normalized.startswith("test/")
        or "/test/" in normalized
    ):
        return True
    base = normalized.rsplit("/", 1)[-1]
    return (
        base.startswith("test_")
        or "_test." in base
        or ".test." in base
        or ".spec." in base
        or "_spec." in base
    )


def _triggers_test_integrity_guard(entry: ChangedFileMetadata) -> bool:
    current_is_test = _is_test_file_path(entry.filename)
    prev_is_test = bool(
        entry.previous_filename and _is_test_file_path(entry.previous_filename)
    )
    if prev_is_test and not current_is_test:
        # Renaming a test file out of test paths disables test coverage without owner approval.
        return True
    if not current_is_test and not prev_is_test:
        return False
    return entry.status == "removed" or (entry.deletions > 0 and entry.additions == 0)


PR_BUDGET_AGGREGATE_SCHEMA = "code_mower.prBudgetAggregate.v1"


def _as_non_negative_int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _has_explicit_file_line_counts(entry: Any) -> bool:
    if isinstance(entry, ChangedFileMetadata):
        return (
            entry.has_line_counts is True
            and _as_non_negative_int(entry.additions) is not None
            and _as_non_negative_int(entry.deletions) is not None
        )
    if isinstance(entry, Mapping):
        return _as_non_negative_int(entry.get("additions")) is not None and _as_non_negative_int(entry.get("deletions")) is not None
    if isinstance(entry, tuple) and len(entry) >= 4:
        return _as_non_negative_int(entry[2]) is not None and _as_non_negative_int(entry[3]) is not None
    return False


def _is_pure_file_deletion(entry: ChangedFileMetadata) -> bool:
    """Return True iff entry is a verified pure file removal (status='removed', additions=0)."""
    return (
        str(entry.status or "").strip().lower() == "removed"
        and entry.has_line_counts is True
        and _as_non_negative_int(entry.additions) == 0
        and _as_non_negative_int(entry.deletions) is not None
        and entry.previous_filename is None
    )


def _snapshot_pure_deletion_exclusions(snapshot: PullRequestSnapshot) -> tuple[int, int]:
    """Return ``(excluded_deleted_lines, excluded_deleted_files)`` when per-file metadata is complete and consistent.

    Fails closed (returns ``(0, 0)``) when changed-file metadata is missing,
    incomplete, lacks explicit per-file line counts, contains duplicate paths,
    or disagrees with PR-level totals.
    """
    if snapshot.changed_files is None or snapshot.changed_files_incomplete:
        return (0, 0)
    if not all(_has_explicit_file_line_counts(item) for item in snapshot.changed_files):
        return (0, 0)
    normalized: list[ChangedFileMetadata] = []
    seen_filenames: set[str] = set()
    for item in snapshot.changed_files:
        parsed = _normalize_changed_file_entry(item)
        if parsed is None or _as_non_negative_int(parsed.additions) is None or _as_non_negative_int(parsed.deletions) is None:
            return (0, 0)
        norm_name = parsed.filename.replace("\\", "/")
        while norm_name.startswith("./"):
            norm_name = norm_name[2:]
        norm_name = norm_name.lstrip("/")
        if not norm_name or norm_name in seen_filenames:
            return (0, 0)
        seen_filenames.add(norm_name)
        normalized.append(parsed)
    for raw_files in (snapshot.changed_files_count, snapshot.pr_changed_files):
        if raw_files is not None:
            expected_files = _as_non_negative_int(raw_files)
            if expected_files is None or len(normalized) != expected_files:
                return (0, 0)
    file_added = sum(entry.additions for entry in normalized)
    file_deleted = sum(entry.deletions for entry in normalized)
    for raw_val, actual in (
        (snapshot.additions, file_added),
        (snapshot.deletions, file_deleted),
        (snapshot.pr_changed_lines, file_added + file_deleted),
    ):
        if raw_val is not None:
            expected = _as_non_negative_int(raw_val)
            if expected is None or actual != expected:
                return (0, 0)
    removed = [entry for entry in normalized if _is_pure_file_deletion(entry)]
    return (sum(entry.deletions for entry in removed), len(removed))


def evaluate_snapshot_pr_budget(
    snapshot: PullRequestSnapshot,
    *,
    thresholds: pr_budget.PrBudgetThresholds | None = None,
) -> pr_budget.PrBudgetReport | None:
    """Compute an advisory PR budget report from snapshot metadata (never blocks merge)."""
    diff_bytes = _as_non_negative_int(snapshot.diff_bytes)
    additions = _as_non_negative_int(snapshot.additions)
    deletions = _as_non_negative_int(snapshot.deletions)
    files_count = _as_non_negative_int(snapshot.changed_files_count)
    if additions is not None and deletions is not None and files_count is not None:
        return pr_budget.evaluate_pr_budget(
            added_lines=additions,
            deleted_lines=deletions,
            changed_files=files_count,
            diff_bytes=diff_bytes,
            thresholds=thresholds,
        )
    if snapshot.changed_files is not None and not snapshot.changed_files_incomplete:
        if not all(_has_explicit_file_line_counts(item) for item in snapshot.changed_files):
            return None
        normalized = [
            parsed for item in snapshot.changed_files if (parsed := _normalize_changed_file_entry(item)) is not None
        ]
        if len(normalized) != len(snapshot.changed_files):
            return None
        return pr_budget.evaluate_pr_budget(
            added_lines=sum(entry.additions for entry in normalized),
            deleted_lines=sum(entry.deletions for entry in normalized),
            changed_files=len(normalized),
            diff_bytes=diff_bytes,
            thresholds=thresholds,
        )
    return None


_VERDICT_SEVERITY: Mapping[str, int] = {
    "error": 3,
    "failure": 2,
    "pending": 1,
    "success": 0,
}


def aggregate_shared_head_verdict(verdicts: Sequence[GateVerdict]) -> GateVerdict:
    """Deterministically combine verdicts for open PRs sharing one ``head_sha``.

    GitHub commit statuses are keyed by ``(repo, head_sha, context)`` rather
    than PR number. Sorting by ``pr_number`` and selecting the strictest state
    (``error`` > ``failure`` > ``pending`` > ``success``) ensures the published
    status is completely order-independent and never oscillates when multiple
    open PRs point at the same commit.
    """

    if not verdicts:
        raise ValueError("aggregate_shared_head_verdict requires at least one verdict")
    by_pr: dict[int, GateVerdict] = {}
    for verdict in verdicts:
        by_pr[verdict.pr_number] = verdict
    ordered = [by_pr[pr_num] for pr_num in sorted(by_pr)]
    if len(ordered) == 1:
        return ordered[0]

    strictest_rank = max(_VERDICT_SEVERITY.get(v.state, 3) for v in ordered)
    strictest = [v for v in ordered if _VERDICT_SEVERITY.get(v.state, 3) == strictest_rank]
    primary = strictest[0]
    pr_list = ", ".join(f"#{v.pr_number}" for v in ordered)
    description = f"Shared HEAD ({pr_list}): #{primary.pr_number} {primary.description}"[:140]
    reasons = tuple(sorted({r for v in ordered for r in v.reasons} | {"shared_head_aggregated"}))
    budget_entries = [(v.pr_number, v.pr_budget, v.pr_budget_summary) for v in ordered if v.pr_budget is not None]
    unevaluated_prs = [v.pr_number for v in ordered if v.pr_budget is None]
    agg_budget: dict[str, Any] | None = None
    agg_summary: str | None = None
    if budget_entries:
        exceeded = [entry for entry in budget_entries if entry[1].get("within_budget") is False]
        has_unknown = any(entry[1].get("within_budget") is None for entry in budget_entries)
        complete = not unevaluated_prs and not has_unknown
        agg_within: bool | None = False if exceeded else (True if complete else None)
        agg_budget = {
            "schema": PR_BUDGET_AGGREGATE_SCHEMA,
            "advisory": True,
            "within_budget": agg_within,
            "complete": complete,
            "unevaluated_prs": unevaluated_prs,
            "breaches": [f"PR #{pr_num}: {msg}" for pr_num, b, _ in exceeded for msg in (b.get("breaches") or ())],
            "recommendations": list(dict.fromkeys(rec for _, b, _ in exceeded for rec in (b.get("recommendations") or ()))),
            "by_pr": {str(pr_num): dict(b) for pr_num, b, _ in budget_entries},
        }
        summary_lines = [f"PR #{pr_num}: {summary}" for pr_num, _, summary in (exceeded or budget_entries) if summary]
        if unevaluated_prs:
            missing_list = ", ".join(f"PR #{num}" for num in unevaluated_prs)
            summary_lines.append(f"PR budget (advisory): incomplete ({missing_list} unevaluated)")
        agg_summary = "\n".join(summary_lines) if summary_lines else None
    return GateVerdict(
        repo=primary.repo,
        pr_number=ordered[0].pr_number,
        head_sha=primary.head_sha,
        state=primary.state,
        description=description,
        context=primary.context,
        target_url=primary.target_url,
        reasons=reasons,
        pr_budget=agg_budget,
        pr_budget_summary=agg_summary,
        auto_approve_eligible=all(v.auto_approve_eligible for v in ordered),
        auto_approve_demoted=any(v.auto_approve_demoted for v in ordered),
    )


def _extract_p2_followup_findings(snapshot: PullRequestSnapshot, *, remaining_ids: Sequence[str], blocked_lanes: Sequence[str] = (), is_trusted_check_run: Callable[[Mapping[str, Any]], bool] | None, blocker_severities: Sequence[str]) -> tuple[p2_cap.P2FollowupFinding, ...]:
    """Extract sanitized remaining P2 findings from newest winning current-head Check Runs."""
    from .gate_evaluator import _normalize_audit_product_lane

    remaining_set, blocked_set, target_sha = set(remaining_ids), set(blocked_lanes), snapshot.head_sha.lower()
    if not remaining_set: return ()  # noqa: E701
    by_id: dict[str, tuple[tuple[int, float], p2_cap.P2FollowupFinding]] = {}
    if is_trusted_check_run is not None:
        for (_sha, lane), (_k, run) in policy_parity._latest_trusted_check_runs(snapshot.check_runs, target_sha=target_sha, is_trusted_check_run=is_trusted_check_run, norm_lane=_normalize_audit_product_lane, expected_pr_number=snapshot.pr_number).items():
            if (not blocked_set or lane in blocked_set) and str(run.get("status") or "").lower() == "completed" and str(run.get("conclusion") or "").lower() == "failure" and (ts := policy_parity._valid_check_run_ts(run)) and policy_parity._check_run_after_base_change(run, snapshot.latest_base_change_at) and (rows := policy_parity.parse_check_run_findings(run, expected_lane=lane, expected_pr_number=snapshot.pr_number, norm_lane=_normalize_audit_product_lane, blocker_severities=blocker_severities)) is not None:
                pts = policy_parity.p2_cap._parse_timestamp(ts)
                for row in rows:
                    if row["severity"] == "P2" and (fid := row["finding_id"]) in remaining_set and (fid not in by_id or pts >= by_id[fid][0]):
                        by_id[fid] = (pts, p2_cap.P2FollowupFinding(finding_id=fid, file=str(row["file"]), line=ln if type(ln := row.get("line")) is int and ln > 0 else None, summary=str(row["title"]), lane=lane))
    return tuple(by_id[fid][1] for fid in sorted(by_id))


def _format_p2_followup_issue_body(*, repo_slug: str, pr_number: int, head_sha: str, evaluation: p2_cap.P2CapEvaluation, findings: Sequence[p2_cap.P2FollowupFinding] = ()) -> str:
    """Format a bounded, sanitized P2 follow-up issue body with exact deduplication marker."""
    safe_ids = p2_cap._normalize_finding_ids(evaluation.remaining_finding_ids)
    entry_marker = p2_graduation.format_p2_followup_entry_marker(pr_number=pr_number, head_sha=head_sha, remaining_finding_ids=safe_ids)
    def _render(items: Sequence[p2_cap.P2FollowupFinding]) -> str:
        md = p2_cap.format_p2_followup_markdown(repo_slug=repo_slug, pr_number=pr_number, head_sha=head_sha, evaluation=evaluation, findings=items)
        if missing := [fid for fid in safe_ids if f"`{fid}`" not in md]: md = f"{md.rstrip()}\n\n**Additional remaining P2 finding IDs:**\n" + "\n".join(f"- `{fid}`" for fid in missing) + "\n"  # noqa: E701
        return f"{md.replace('<!--', '').replace('-->', '').rstrip()}\n\n{entry_marker}\n"
    body = _render(findings)
    if len(body) > 16_384: body = _render(())  # noqa: E701
    return f"{body.split(p2_graduation.P2_FOLLOWUP_ENTRY_MARKER_PREFIX, 1)[0].rstrip()[: max(1, 16_384 - len(entry_marker) - 8)].rstrip()}\n\n{entry_marker}\n" if len(body) > 16_384 else body


def _maybe_log_p2_cap_followup(reconciler: Any, snapshot: PullRequestSnapshot, confirmed_pr: Mapping[str, Any], *, verdict: GateVerdict, repo_mode: str, publish_context: str | None, snapshot_policy_gen: int, dry_run: bool = False, posted_graduation: list[bool] | None = None) -> tuple[PullRequestSnapshot, GateVerdict] | _HeadMoved:
    """Auto-file sanitized P2 follow-up issue + PR graduation comment in ``active_pr_ops``."""
    from .gate_evaluator import (
        _NON_AGENT_BUILDER_LANES,
        _allow_solo_org,
        _builder_vendors,
        _compute_p2_cap_context,
        _has_recognized_agent_builder_provenance,
        _is_trusted_audit_check_run,
        _normalize_audit_lane,
        _normalize_audit_product_lane,
        _snapshot_changed_paths,
        _verified_external_bot_commit_author,
        _verified_external_bot_pr_author,
        extract_exact_head_audit_verdicts,
        has_exact_head_owner_gate_override,
        validate_trusted_audit_identities,
    )
    from .snapshot_builder import _pr_metadata_fingerprint

    slug, profile, policy = snapshot.repo, reconciler._client.profile, snapshot.repo_policy
    conf_head_repo = confirmed_pr.get("head", {}).get("repo") if isinstance(confirmed_pr.get("head"), Mapping) else None
    is_graduated_verdict, is_followup_pending = (verdict.state == "success" and verdict.reasons == ("p2_round_limit_graduated",)), (verdict.state == "pending" and verdict.reasons == ("p2_cap_followup_logging_required",))
    is_pr_ops = profile.name == "active_pr_ops" and profile.allows_pr_ops and reconciler._client.token_provider.config.profile.name == "active_pr_ops"
    if (not is_graduated_verdict and not is_followup_pending) or (not is_pr_ops and not (is_graduated_verdict and policy is not None and type(policy.p2_followup_issue) is int)) or reconciler._client.token_provider.is_halted_for(repo=slug) or not reconciler._fetch_comments_metadata or snapshot.state != "open" or snapshot.draft or policy is None or policy.policy_error is not None or policy.p2_round_limit is None or policy.p2_limit_require_owner:
        return snapshot, verdict
    can_auto_log = is_pr_ops and not (dry_run or repo_mode != "active" or publish_context != GATE_STATUS_CONTEXT or policy.p2_followup_issue != "auto" or not {"create_p2_followup_issue", "post_p2_graduation_comment"}.issubset(profile.allowed_mutations) or not isinstance(conf_head_repo, Mapping) or str(conf_head_repo.get("full_name") or "").strip().lower() != slug or (snapshot.repo_id is not None and type(conf_head_repo.get("id")) is int and conf_head_repo["id"] != snapshot.repo_id))
    if is_followup_pending and not can_auto_log: return snapshot, verdict  # noqa: E701

    def _resolve_p2_ctx(snap: PullRequestSnapshot, pr_obj: Mapping[str, Any], *, require_config_bi: bool = False, check_lineage: bool = True) -> tuple[p2_cap.P2CapEvaluation, tuple[str, ...], tuple[str, ...], tuple[str, ...], Callable[[Mapping[str, Any]], bool] | None, tuple[str, ...]] | None:
        if snap.repo_policy is None: return None  # noqa: E701
        contribs: set[str] = set()
        if check_lineage:
            cfg = (snap.repo_policy.pr_ops_config if isinstance(snap.repo_policy.pr_ops_config, Mapping) else None) or {}
            if require_config_bi and "builder_identity" not in cfg: return None  # noqa: E701
            commits = reconciler._client.list_pull_commits(slug, snap.pr_number)
            shas = [s for r in commits if isinstance(r, Mapping) and policy_parity._FULL_SHA_RE.fullmatch(s := str(r.get("sha") or "").strip().lower())]
            if type(exp_c := pr_obj.get("commits")) is not int or exp_c < 1 or len(commits) != exp_c or len(set(shas)) != exp_c or shas[-1] != snap.head_sha.lower() or any(not isinstance(r.get("commit"), Mapping) or not isinstance(r["commit"].get("message"), str) for r in commits): return None  # noqa: E701
            owners, lin_cfg = policy_parity.merge_decision_authorities(snap.repo_policy.owner_logins, snap.owner_logins), (cfg if "builder_identity" in cfg else {"builder_identity": policy_parity.policy_spec._canonical_builder_identity()})
            ext_pr_ok = _verified_external_bot_pr_author(pr_obj) is not None
            _, lin = pr_ops_parity.lib.lineage_decision(pr_ops_parity.lineage_core.Target(slug, snap.pr_number, snap.head_ref, snap.head_sha.lower()), pr_ops_parity.lib.lineage_identity(lin_cfg), pr_ops_parity.lineage_core.Authorities(policy_parity.effective_decision_authorities(snap, owners=owners)), pr_ops_parity.lineage_core.History(list(snap.comments)), author=snap.author, labels=snap.labels, commit_messages=tuple(r["commit"]["message"] for r in commits), commit_authors=tuple(_verified_external_bot_commit_author(r) if ext_pr_ok else None for r in commits))
            if lin.status != "ready": return None  # noqa: E701
            snap_builders = {_normalize_audit_lane(v) for v in _builder_vendors(snap.labels)}
            if pr_ops_parity.lineage_core.EXTERNAL_BOT_LANE in snap_builders and lin.current_writer != pr_ops_parity.lineage_core.EXTERNAL_BOT_LANE: return None  # noqa: E701
            contribs = {n for raw in (*_builder_vendors(snap.labels), *lin.contributors, lin.current_writer or "") if (n := _normalize_audit_lane(raw)) and n not in _NON_AGENT_BUILDER_LANES}
        _excl = lambda ln: ln in contribs or any(vendor_families.same_vendor_family(ln, b) for b in contribs)  # noqa: E731
        ehv = extract_exact_head_audit_verdicts(snap, trusted_audit_app_slugs=reconciler._trusted_audit_app_slugs, trusted_audit_creators=reconciler._trusted_audit_creators)
        sl, cl = validate_trusted_audit_identities(trusted_audit_app_slugs=reconciler._trusted_audit_app_slugs, trusted_audit_creators=reconciler._trusted_audit_creators)
        pa = str(snap.author or "").strip().lower()
        itcr = (lambda r: _is_trusted_audit_check_run(r, pr_author=pa, trusted_creators_lower=cl, trusted_app_slugs_lower=sl)) if sl else None
        bsevs = policy_parity.effective_snapshot_blocker_severities(snap, _snapshot_changed_paths(snap))
        _, _, p2e, pbl = policy_parity.collect_publication_signals(snap, exact_head_verdicts=ehv, collect_p2_history=True, norm_lane=_normalize_audit_product_lane, allow_solo_owner_self=_has_recognized_agent_builder_provenance(snap.labels), repo_owner=slug.split("/", 1)[0].lower() if "/" in slug else "", is_trusted_check_run=itcr, blocker_severities=bsevs)
        owners_p2 = policy_parity.merge_decision_authorities(snap.repo_policy.owner_logins, snap.owner_logins)
        has_test_appr = snap.owner_approved or (not snap.owner_changes_requested and (policy_parity.has_exact_head_test_integrity_waiver(snap.comments, authorities=policy_parity.effective_decision_authorities(snap, owners=owners_p2), owner_authorities=owners_p2, head_sha=snap.head_sha, pr_author=snap.author, base_ref=snap.base_ref, base_sha=snap.base_sha, latest_base_change_at=snap.latest_base_change_at, allow_solo_owner_self=_has_recognized_agent_builder_provenance(snap.labels), repo_owner=slug.split("/", 1)[0].lower() if "/" in slug else "", allow_solo_org=_allow_solo_org(snap.repo_policy, repo_owner_type=snap.repo_owner_type)) or policy_parity.has_control_plane_resolve(snap, "test_integrity", allow_solo_owner_self=_has_recognized_agent_builder_provenance(snap.labels), allow_solo_org=_allow_solo_org(snap.repo_policy, repo_owner_type=snap.repo_owner_type))))
        blk_lanes = sorted(ln for ln, st in ehv.items() if st == "blocked")
        if any(_excl(ln) for ln in blk_lanes): return None  # noqa: E701
        extra_lbls, p2e_filt, prot_p = set(snap.labels) | {f"builder:{v}" for v in contribs}, tuple(e for e in p2e if not _excl(e.lane)), tuple(dict.fromkeys((*DEFAULT_PROTECTED_PATH_PREFIXES, *snap.repo_policy.protected_paths)))
        c = _compute_p2_cap_context(snap, label_set=extra_lbls, blocked_head_lanes=blk_lanes, pub_blocked_lanes=pbl, exact_head_verdicts=ehv, p2_entries=p2e_filt, require_changed_files=True, protected_paths=prot_p, has_test_integrity_approval=has_test_appr, trusted_audit_creators=reconciler._trusted_audit_creators)
        if not isinstance(c, tuple) or c[1] or not c[0].eligible or c[0].require_owner or not c[2]: return None  # noqa: E701
        if (extra_lbls != set(snap.labels) or len(p2e_filt) != len(p2e)) and (not isinstance(bc := _compute_p2_cap_context(snap, label_set=set(snap.labels), blocked_head_lanes=blk_lanes, pub_blocked_lanes=pbl, exact_head_verdicts=ehv, p2_entries=p2e, require_changed_files=True, protected_paths=prot_p, has_test_integrity_approval=has_test_appr, trusted_audit_creators=reconciler._trusted_audit_creators), tuple) or bc[0] != c[0]): return None  # noqa: E701
        return (c[0], tuple(blk_lanes), c[2], c[3], itcr, bsevs)

    def _valid_logged_issue(ref: int | str | None, *, eval_obj: p2_cap.P2CapEvaluation, snap: PullRequestSnapshot, trusted: Sequence[str]) -> bool:
        if snap.repo_policy is None or (pfi := snap.repo_policy.p2_followup_issue) is None: return True  # noqa: E701
        m_ref = re.fullmatch(r"(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#([1-9][0-9]*)", ref.strip()) if isinstance(ref, str) else None
        ref_num = ref if (type(ref) is int and ref > 0) else (int(m_ref.group(2)) if (m_ref is not None and (not m_ref.group(1) or m_ref.group(1).lower() == slug)) else None)
        return ref_num is not None and (type(pfi) is not int or ref_num == pfi) and reconciler._client.verify_p2_followup_issue(slug, ref_num, pr_number=snap.pr_number, head_sha=snap.head_sha, remaining_finding_ids=eval_obj.remaining_finding_ids, trusted_authors=trusted)
    def _guard_graduated(snap: PullRequestSnapshot, pr_obj: Mapping[str, Any], v: GateVerdict) -> tuple[PullRequestSnapshot, GateVerdict]:
        if v.state != "success" or v.reasons != ("p2_round_limit_graduated",): return snap, v  # noqa: E701
        if (ctx := _resolve_p2_ctx(snap, pr_obj, check_lineage=is_pr_ops)) is None: return snap, GateVerdict(snap.repo, snap.pr_number, snap.head_sha, "failure", f"Audit blocked: P2 graduation rejected by builder lineage on {snap.head_sha[:7]}.", reasons=("audit_blocked",))  # noqa: E701
        bot_g = str(getattr(reconciler._client, "status_creator_login", None) or snap.app_bot_login or "").strip().lower()
        trusted_g = tuple(dict.fromkeys((*ctx[3], *([bot_g] if bot_g else []))))
        hit = policy_parity.find_winning_p2_graduation_marker(ctx[0], comments=snap.comments, pr_number=snap.pr_number, head_sha=snap.head_sha, trusted_authors=trusted_g, base_ref=snap.base_ref, base_sha=snap.base_sha, latest_base_change_at=snap.latest_base_change_at)
        if hit is None or not _valid_logged_issue(hit[1], eval_obj=ctx[0], snap=snap, trusted=trusted_g): return snap, GateVerdict(snap.repo, snap.pr_number, snap.head_sha, "pending", f"P2 cap {ctx[0].counted_rounds}/{ctx[0].limit} follow-up issue unavailable on {snap.head_sha[:7]}.", reasons=("p2_cap_followup_logging_required",))  # noqa: E701
        return snap, v
    if is_graduated_verdict:
        try: g_snap, g_verdict = _guard_graduated(snapshot, confirmed_pr, verdict)  # noqa: E701
        except _FATAL_AUTH_ERRORS: raise  # noqa: E701
        except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, ValueError):
            return snapshot, GateVerdict(snapshot.repo, snapshot.pr_number, snapshot.head_sha, "pending", f"P2 graduation lineage verification unavailable for {snapshot.head_sha[:7]}.", reasons=("p2_graduation_lineage_unverified",))
        if g_verdict.reasons != ("p2_cap_followup_logging_required",) or not can_auto_log: return g_snap, g_verdict  # noqa: E701
        verdict = g_verdict
    with reconciler._policy_lock:
        if reconciler._policy_generations.get(slug, 0) != snapshot_policy_gen or slug in reconciler._p2_followup_identity_mismatch_repos: return snapshot, verdict  # noqa: E701

    def _live_pr_unchanged(pr_obj: Any, ref_pr: Mapping[str, Any]) -> bool:
        if not isinstance(pr_obj, Mapping) or str(pr_obj.get("state") or "").strip().lower() != "open" or bool(pr_obj.get("draft", False)) or bool(pr_obj.get("merged_at")): return False  # noqa: E701
        lh, lb = (pr_obj.get("head") if isinstance(pr_obj.get("head"), Mapping) else {}), (pr_obj.get("base") if isinstance(pr_obj.get("base"), Mapping) else {})
        lhr = lh.get("repo") if isinstance(lh.get("repo"), Mapping) else None
        return str(lh.get("sha") or "").strip().lower() == snapshot.head_sha.lower() and bool(snapshot.base_ref.strip()) and str(lb.get("ref") or "").strip() == snapshot.base_ref.strip() and bool(snapshot.base_sha.strip()) and str(lb.get("sha") or "").strip().lower() == snapshot.base_sha.lower() and isinstance(lhr, Mapping) and str(lhr.get("full_name") or "").strip().lower() == slug and (snapshot.repo_id is None or type(lhr.get("id")) is not int or lhr["id"] == snapshot.repo_id) and _pr_metadata_fingerprint(pr_obj) == _pr_metadata_fingerprint(ref_pr)

    def _drift_event(pr_obj: Any = None) -> _HeadMoved:
        lh = pr_obj.get("head") if isinstance(pr_obj, Mapping) and isinstance(pr_obj.get("head"), Mapping) else {}
        lr = (pr_obj.get("base") or {}).get("repo") if isinstance(pr_obj, Mapping) and isinstance(pr_obj.get("base"), Mapping) else None
        live_sha, rid = str(lh.get("sha") or "").strip().lower(), (lr["id"] if isinstance(lr, Mapping) and type(lr.get("id")) is int and lr["id"] > 0 else snapshot.repo_id)
        return _HeadMoved(head_sha=live_sha, repo_id=rid, reason="head_moving") if (live_sha and live_sha != snapshot.head_sha.lower()) else _HeadMoved(head_sha=snapshot.head_sha, repo_id=rid, reason="pr_metadata_drifted")

    def _refresh_confirmed() -> tuple[PullRequestSnapshot, GateVerdict, Mapping[str, Any]] | _HeadMoved:
        cur_pr = reconciler._client.get_pull_request(slug, snapshot.pr_number)
        if not _live_pr_unchanged(cur_pr, confirmed_pr): return _drift_event(cur_pr)  # noqa: E701
        fresh_snap, cur_pr2 = reconciler._build_snapshot(slug, cur_pr), reconciler._client.get_pull_request(slug, snapshot.pr_number)
        ov_bad = fresh_snap.invalid_gate_override_reason is None and bool(reconciler._gate_override_label) and bool(fresh_snap.owner_logins) and any(lbl.strip().lower() == reconciler._gate_override_label for lbl in fresh_snap.labels) and not has_exact_head_owner_gate_override(reconciler._client.list_issue_timeline(slug, snapshot.pr_number), labels=fresh_snap.labels, head_sha=fresh_snap.head_sha, owner_logins=fresh_snap.owner_logins, override_label=reconciler._gate_override_label, pr_author=fresh_snap.author, repo=fresh_snap.repo)
        if ov_bad or not _live_pr_unchanged(cur_pr2, cur_pr) or fresh_snap.repo_policy != policy or reconciler._effective_publish_context(slug, reconciler.publish_context_for_repo(slug), fresh_snap.repo_policy) != GATE_STATUS_CONTEXT: return _drift_event(cur_pr2)  # noqa: E701
        with reconciler._policy_lock:
            if reconciler._policy_generations.get(slug, 0) != snapshot_policy_gen: return _drift_event(cur_pr2)  # noqa: E701
        return fresh_snap, reconciler._evaluator(fresh_snap), cur_pr2

    client_bot, snap_bot = str(getattr(reconciler._client, "status_creator_login", None) or "").strip().lower(), str(snapshot.app_bot_login or "").strip().lower()
    if (client_bot and snap_bot and client_bot != snap_bot) or not (bot_login := client_bot or snap_bot):
        LOGGER.warning("Cloud Gate auto P2 follow-up skipped for %s#%d: app bot login unknown or mismatched", slug, snapshot.pr_number); return snapshot, verdict  # noqa: E702

    try:
        with _p2_followup_pr_lock(slug, snapshot.pr_number):
            with reconciler._policy_lock:
                if slug in reconciler._p2_followup_identity_mismatch_repos: return snapshot, verdict  # noqa: E701
            if isinstance(pre_issue := _refresh_confirmed(), _HeadMoved): return pre_issue  # noqa: E701
            live_snap, live_verdict = _guard_graduated(pre_issue[0], pre_issue[2], pre_issue[1]); live_pr = pre_issue[2]  # noqa: E702
            if live_verdict.state != "pending" or live_verdict.reasons != ("p2_cap_followup_logging_required",): return live_snap, live_verdict  # noqa: E701
            if (live_ctx := _resolve_p2_ctx(live_snap, live_pr, require_config_bi=True)) is None: return live_snap, live_verdict  # noqa: E701
            p2_eval, trusted_live = live_ctx[0], tuple(dict.fromkeys((*live_ctx[3], bot_login)))
            if not live_snap.base_ref.strip() or not live_snap.base_sha.strip(): return live_snap, live_verdict  # noqa: E701
            store, norm_fids, claim_tok, iss_tok, issue_number = reconciler._state_store, tuple(p2_cap._normalize_finding_ids(p2_eval.remaining_finding_ids)), None, None, None
            f_dig, iss_dig = hashlib.sha256("\0".join((*norm_fids, live_snap.base_ref.strip(), live_snap.base_sha.strip().lower(), str(live_snap.latest_base_change_at or "").strip(), str(p2_eval.counted_rounds), str(p2_eval.limit))).encode()).hexdigest(), f"issue:{hashlib.sha256('\0'.join(norm_fids).encode()).hexdigest()}"
            grad_key, issue_key = ("g", slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig), ("i", slug, snapshot.pr_number, snapshot.head_sha.lower(), norm_fids)
            def _mem_put(k: Any, v: Any) -> None:
                with reconciler._policy_lock: reconciler._p2_graduated_claims[k] = v; (reconciler._p2_graduated_claims.popitem(last=False) if len(reconciler._p2_graduated_claims) > 1024 else None)  # noqa: E701,E702
            win_live = policy_parity.find_winning_p2_graduation_marker(p2_eval, comments=live_snap.comments, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, trusted_authors=trusted_live, base_ref=live_snap.base_ref, base_sha=live_snap.base_sha, latest_base_change_at=live_snap.latest_base_change_at)
            def _grad_comment_live(cid: int) -> bool:
                if (win_live is not None and win_live[0] is not None and cid <= win_live[0]) or (c := reconciler._client.get_issue_comment(slug, cid)) is None or (isinstance(iu := c.get("issue_url"), str) and iu.strip() and not iu.rstrip("/").endswith(f"/issues/{snapshot.pr_number}")): return False  # noqa: E701
                return (hit := policy_parity.find_winning_p2_graduation_marker(p2_eval, comments=(c,), pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, trusted_authors=trusted_live, base_ref=live_snap.base_ref, base_sha=live_snap.base_sha, latest_base_change_at=live_snap.latest_base_change_at)) is not None and _valid_logged_issue(hit[1], eval_obj=p2_eval, snap=live_snap, trusted=trusted_live)
            if store is None:
                with reconciler._policy_lock: mem_grad, mem_issue = reconciler._p2_graduated_claims.get(grad_key), reconciler._p2_graduated_claims.get(issue_key)  # noqa: E701
                if mem_grad is not None and (((not is_graduated_verdict or mem_grad[0] == 0) and reconciler._clock() < mem_grad[1]) or (mem_grad[0] > 0 and _grad_comment_live(mem_grad[0]))): (posted_graduation.append(True) if posted_graduation is not None else None); return live_snap, live_verdict  # noqa: E701,E702
                if mem_grad is not None:
                    with reconciler._policy_lock: (reconciler._p2_graduated_claims.pop(grad_key, None) if reconciler._p2_graduated_claims.get(grad_key) == mem_grad else None)  # noqa: E701
                if isinstance(mem_issue, tuple):
                    if reconciler._clock() < mem_issue[1]: (posted_graduation.append(True) if posted_graduation is not None else None); return live_snap, live_verdict  # noqa: E701,E702
                    with reconciler._policy_lock: (reconciler._p2_graduated_claims.pop(issue_key, None) if reconciler._p2_graduated_claims.get(issue_key) == mem_issue else None)  # noqa: E701
                elif mem_issue is not None and reconciler._client.verify_p2_followup_issue(slug, mem_issue, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, remaining_finding_ids=p2_eval.remaining_finding_ids, trusted_authors=trusted_live): issue_number = mem_issue  # noqa: E701
                elif mem_issue is not None:
                    with reconciler._policy_lock: (reconciler._p2_graduated_claims.pop(issue_key, None) if reconciler._p2_graduated_claims.get(issue_key) == mem_issue else None)  # noqa: E701
            def _rel_iss(clear_num: int | None = None) -> None:
                nonlocal iss_tok
                if store is not None and iss_tok is not None: store.release_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), iss_dig, iss_tok, clear_issue_number=clear_num); iss_tok = None  # noqa: E701,E702
            def _rel(clear_num: int | None = None) -> None:
                _rel_iss(clear_num)
                if store is not None and claim_tok is not None: store.release_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig, claim_tok, clear_issue_number=clear_num)  # noqa: E701
            _claim_ok = lambda: store is None or (claim_tok is not None and store.verify_p2_followup_claim(slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig, claim_tok, now=reconciler._clock()) and (iss_tok is None or store.verify_p2_followup_claim(slug, snapshot.pr_number, snapshot.head_sha.lower(), iss_dig, iss_tok, now=reconciler._clock())))  # noqa: E731
            def _policy_ok() -> bool:
                with reconciler._policy_lock: return reconciler._policy_generations.get(slug, 0) == snapshot_policy_gen and slug not in reconciler._p2_followup_identity_mismatch_repos and reconciler._effective_publish_context(slug, reconciler.publish_context_for_repo(slug), policy) == GATE_STATUS_CONTEXT and not reconciler._client.token_provider.is_halted_for(repo=slug)  # noqa: E701
            if store is not None:
                claim_tok, claimed_issue, done_cid = store.claim_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig, now=reconciler._clock(), allow_completed_check=is_graduated_verdict)
                if claim_tok is None and done_cid is not None and not _grad_comment_live(done_cid): claim_tok, claimed_issue, _ = store.claim_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig, now=reconciler._clock(), clear_comment_id=done_cid, allow_completed_check=is_graduated_verdict)  # noqa: E701
                if claim_tok is None: (posted_graduation.append(True) if posted_graduation is not None else None); return live_snap, live_verdict  # noqa: E701,E702
                if claimed_issue is not None and reconciler._client.verify_p2_followup_issue(slug, claimed_issue, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, remaining_finding_ids=p2_eval.remaining_finding_ids, trusted_authors=trusted_live): issue_number = claimed_issue  # noqa: E701
                if issue_number is None:
                    iss_tok, shared_issue, _ = store.claim_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), iss_dig, now=reconciler._clock())
                    if iss_tok is None: _rel(); (posted_graduation.append(True) if posted_graduation is not None else None); return live_snap, live_verdict  # noqa: E701,E702
                    if shared_issue is not None and shared_issue != claimed_issue and reconciler._client.verify_p2_followup_issue(slug, shared_issue, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, remaining_finding_ids=p2_eval.remaining_finding_ids, trusted_authors=trusted_live): issue_number = shared_issue; store.complete_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig, claim_tok, issue_number); _rel_iss()  # noqa: E701,E702
            if issue_number is None:
                issue_number, lookup_truncated = reconciler._client.find_p2_followup_issue(slug, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, remaining_finding_ids=p2_eval.remaining_finding_ids, trusted_authors=trusted_live)
                if issue_number is None and lookup_truncated:
                    _rel(); LOGGER.warning("Cloud Gate auto P2 follow-up deferred for %s#%d: open follow-up issue search truncated", slug, snapshot.pr_number); return live_snap, live_verdict  # noqa: E702
                if issue_number is not None:
                    if store is not None: (store.complete_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), iss_dig, iss_tok, issue_number) if iss_tok is not None else None); (store.complete_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig, claim_tok, issue_number) if claim_tok is not None else None); _rel_iss()  # noqa: E701,E702
                    else: _mem_put(issue_key, issue_number)  # noqa: E701
            if issue_number is None:
                if isinstance(pre_cr := _refresh_confirmed(), _HeadMoved): _rel(); return pre_cr  # noqa: E701,E702
                if (cr_v := _guard_graduated(pre_cr[0], pre_cr[2], pre_cr[1])[1]).state != "pending" or cr_v.reasons != ("p2_cap_followup_logging_required",): _rel(); return pre_cr[0], cr_v  # noqa: E701,E702
                if (cr_ctx := _resolve_p2_ctx(pre_cr[0], pre_cr[2], require_config_bi=True)) is None or cr_ctx[0] != p2_eval or not _policy_ok(): _rel(); return _drift_event(pre_cr[2])  # noqa: E701,E702
                if not _claim_ok(): _rel(); return live_snap, live_verdict  # noqa: E701,E702
                findings = _extract_p2_followup_findings(pre_cr[0], remaining_ids=cr_ctx[0].remaining_finding_ids, blocked_lanes=cr_ctx[1], is_trusted_check_run=cr_ctx[4], blocker_severities=cr_ctx[5])
                try: created = reconciler._client.create_issue(slug, title=f"Code Mower P2 follow-up: PR #{snapshot.pr_number} ({snapshot.head_sha[:12]})", body=_format_p2_followup_issue_body(repo_slug=slug, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, evaluation=cr_ctx[0], findings=findings), labels=(p2_cap.P2_FOLLOWUP_LABEL,), halt_on_forbidden=False)  # noqa: E701
                except GitHubAPIError as exc:
                    if exc.status in {400, 403, 404, 422}: _rel()  # noqa: E701
                    elif store is None: _mem_put(issue_key, (0, reconciler._clock() + 120.0))  # noqa: E701
                    raise
                if store is not None: (store.complete_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), iss_dig, iss_tok, created["number"]) if iss_tok is not None else None); (store.complete_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig, claim_tok, created["number"]) if claim_tok is not None else None)  # noqa: E701,E702
                created_login = str(((created.get("user") or {}).get("login")) or "").strip().lower()
                if created_login != bot_login or created_login not in {a.strip().lower() for a in trusted_live}:
                    with reconciler._policy_lock: reconciler._p2_followup_identity_mismatch_repos.add(slug)  # noqa: E701
                    _rel(); LOGGER.warning("Cloud Gate auto P2 follow-up halted for %s#%d: created issue author %r != expected bot login %r", slug, snapshot.pr_number, created_login, bot_login); return live_snap, live_verdict  # noqa: E702
                issue_number = created["number"]; (_rel_iss() if store is not None else _mem_put(issue_key, issue_number))  # noqa: E702
            if isinstance(pre_post := _refresh_confirmed(), _HeadMoved): _rel(); return pre_post  # noqa: E701,E702
            if (pp_v := _guard_graduated(pre_post[0], pre_post[2], pre_post[1])[1]).state != "pending" or pp_v.reasons != ("p2_cap_followup_logging_required",): _rel(); return pre_post[0], pp_v  # noqa: E701,E702
            pre_ctx = _resolve_p2_ctx(pre_post[0], pre_post[2], require_config_bi=True)
            if pre_ctx is None or pre_ctx[0] != p2_eval or not reconciler._client.verify_p2_followup_issue(slug, issue_number, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, remaining_finding_ids=pre_ctx[0].remaining_finding_ids, trusted_authors=trusted_live) or not _policy_ok():
                _rel(); return _drift_event(pre_post[2])  # noqa: E702
            if not pre_post[0].base_ref.strip() or not pre_post[0].base_sha.strip() or not _claim_ok(): _rel(); return pre_post[0], pp_v  # noqa: E701,E702
            grad_comment_body = p2_graduation.format_p2_graduation_comment(pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, evaluation=pre_ctx[0], followup_issue_ref=f"#{issue_number}", base_ref=pre_post[0].base_ref.strip(), base_sha=pre_post[0].base_sha.strip())
            try: posted = reconciler._client.post_managed_issue_comment(slug, snapshot.pr_number, grad_comment_body, halt_on_forbidden=False, allow_retry=False)  # noqa: E701
            except GitHubAPIError as exc:
                if exc.status in {400, 403, 404, 422}: _rel()  # noqa: E701
                elif store is None: _mem_put(grad_key, (0, reconciler._clock() + 120.0))  # noqa: E701
                raise
            if (posted_login := str(((posted.get("user") or {}).get("login")) or "").strip().lower()) and posted_login != bot_login:
                with reconciler._policy_lock: reconciler._p2_followup_identity_mismatch_repos.add(slug)  # noqa: E701
                _rel(); LOGGER.warning("Cloud Gate auto P2 follow-up halted for %s#%d: comment author %r != expected bot login %r", slug, snapshot.pr_number, posted_login, bot_login); return pre_post[0], pp_v  # noqa: E702
            cid = raw_cid if type(raw_cid := posted.get("id")) is int and raw_cid >= 1 else 1
            if store is not None and claim_tok is not None: store.complete_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig, claim_tok, issue_number, comment_id=cid, now=reconciler._clock())  # noqa: E701
            elif store is None: _mem_put(grad_key, (cid, reconciler._clock() + 120.0))  # noqa: E701
            if posted_graduation is not None: posted_graduation.append(True)  # noqa: E701
            if isinstance(post := _refresh_confirmed(), _HeadMoved): return post  # noqa: E701
            return _guard_graduated(post[0], post[2], post[1])
    except _FATAL_AUTH_ERRORS: raise  # noqa: E701
    except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, ValueError, GateStateStoreError, sqlite3.Error) as exc:
        LOGGER.warning("Cloud Gate auto P2 follow-up logging failed for %s#%d (%s): %s", slug, snapshot.pr_number, snapshot.head_sha[:12], exc); return snapshot, verdict  # noqa: E702
