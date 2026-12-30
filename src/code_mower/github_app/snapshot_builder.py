"""Read-only GitHub PR snapshot assembly, inventory fetching, and peer verdict collection.

Extracted from ``reconciler.py`` as part of the v4.0 Reconciler pipeline
decomposition. This module MUST NOT import ``reconciler.py`` (zero circular
imports); all collaborator calls go through the passed ``reconciler`` runtime
handle or leaf modules (``auth``, ``client``, ``gate_decisions``,
``gate_evaluator``, ``gate_events``, ``models``, ``policy_parity``,
``pr_ops_parity``, ``profiles``, ``runtime``).
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Mapping, Sequence
from typing import Any

from . import policy_parity, pr_ops_parity
from .auth import GitHubAppAuthError
from .client import GitHubAPIError
from .gate_decisions import _as_non_negative_int
from .gate_evaluator import (
    FAILING_CHECK_CONCLUSIONS,
    PASSING_CHECK_CONCLUSIONS,
    RECOGNIZED_BUILDER_LANES,
    _INTERNAL_HOUSEKEEPING_CHECK_RE,
    _INTERNAL_HOUSEKEEPING_WORKFLOW_RE,
    _PULL_REQUEST_HOUSEKEEPING_WORKFLOW_RE,
    _allow_solo_org,
    _extract_actions_run_id,
    _has_external_bot_label,
    _has_owner_changes_requested,
    _has_recognized_agent_builder_provenance,
    _is_internal_code_mower_check,
    _is_trusted_audit_check_run,
    _normalize_audit_lane,
    _normalize_audit_product_lane,
    _verified_external_bot_commit_author,
    _verified_external_bot_pr_author,
    has_exact_head_owner_approval,
    has_exact_head_owner_gate_override,
    validate_trusted_audit_identities,
)
from .gate_events import sanitize_pr_title
from .models import ChangedFileMetadata, GateVerdict, PullRequestSnapshot
from .profiles import PermissionProfileError
from .runtime import MAX_HEAD_RACE_RETRIES, _FATAL_AUTH_ERRORS, _transient_error_label
from .state_store import GateStateStoreError

_MAX_PUBLICATION_RUNS_PER_PR = 5
_MAX_WORKFLOW_META_CACHE_ENTRIES = 4096
_WORKFLOW_META_404_TTL_SECONDS = 60.0
GITHUB_PULL_FILES_API_CAP = 3000


def _pr_metadata_fingerprint(pr_payload: Mapping[str, Any]) -> tuple[Any, ...]:
    """Canonical tuple of gate-relevant PR metadata for snapshot drift detection."""

    head_obj = pr_payload.get("head") or {}
    base_obj = pr_payload.get("base") or {}
    repo_obj = base_obj.get("repo") or {}
    labels = tuple(
        sorted(
            str(item.get("name") or "")
            for item in (pr_payload.get("labels") or [])
            if isinstance(item, Mapping) and item.get("name")
        )
    )
    raw_changed_files = pr_payload.get("changed_files")
    changed_files = (
        raw_changed_files
        if type(raw_changed_files) is int and raw_changed_files >= 0
        else None
    )
    return (
        str(pr_payload.get("state") or "").lower(),
        str(head_obj.get("sha") or "").lower(),
        labels,
        bool(pr_payload.get("draft", False)),
        str(base_obj.get("ref") or ""),
        str(base_obj.get("sha") or "").lower(),
        changed_files,
        _as_non_negative_int(pr_payload.get("additions")),
        _as_non_negative_int(pr_payload.get("deletions")),
        str(head_obj.get("ref") or ""),
        str((pr_payload.get("user") or {}).get("login") or ""),
        str(repo_obj.get("default_branch") or ""),
        repo_obj.get("private") if type(repo_obj.get("private")) is bool else None,
    )


def fetch_authoritative_open_pulls(
    reconciler: Any,
    slug: str,
    *,
    force: bool = False,
    include_pr_number: int | None = None,
) -> tuple[tuple[Mapping[str, Any], ...], bool, str | None]:
    """Fetch or conditionally revalidate the single authoritative open-PR inventory.

    Pairs each cached open-PR inventory strictly with its own ETag under a per-repo
    lock, only reusing a cached inventory when its paired ETag is validated by
    ``304 Not Modified``. On every ``200 OK`` refresh (from ``poll_once``,
    commit-level webhooks, or shared-HEAD peer discovery), atomically updates both
    the paired ``(etag, open_pulls)`` cache and ``checkpoint.open_prs_by_repo`` /
    ``pr_heads`` / ``last_seen_updated_at``.
    """

    pulls_etag_path = reconciler._client.open_pulls_etag_path(slug)
    with reconciler._get_repo_inventory_lock(slug):
        cached_entry = reconciler._open_pulls_cache.get(slug)
        client_etag = reconciler._client.get_cached_etag(pulls_etag_path)
        has_paired_cache = (
            cached_entry is not None
            and bool(cached_entry[0])
            and client_etag == cached_entry[0]
        )
        use_conditional = (not force) and has_paired_cache
        pulls, not_modified, etag = reconciler._client.list_open_pulls(
            slug, use_etag=use_conditional, update_etag=True
        )
        if not_modified and has_paired_cache and cached_entry is not None:
            return cached_entry[1], True, etag or cached_entry[0]

        if not_modified:
            # Never pair a 304 response with a missing or mismatched inventory.
            pulls, not_modified, etag = reconciler._client.list_open_pulls(
                slug, use_etag=False, update_etag=True
            )

        fresh_tuple = tuple(pulls)
        cleaned_etag = str(etag or "").strip()
        if cleaned_etag:
            reconciler._open_pulls_cache[slug] = (cleaned_etag, fresh_tuple)
        else:
            reconciler._open_pulls_cache.pop(slug, None)

        open_pr_numbers: list[int] = []
        pr_heads: list[tuple[int, str]] = []
        latest_updated = ""
        for pr in fresh_tuple:
            pr_num = pr.get("number")
            if type(pr_num) is not int or pr_num <= 0:
                continue
            open_pr_numbers.append(pr_num)
            pr_head = str((pr.get("head") or {}).get("sha") or "").lower()
            if pr_head:
                pr_heads.append((pr_num, pr_head))
            updated_at = str(pr.get("updated_at") or "")
            if updated_at > latest_updated:
                latest_updated = updated_at
        if include_pr_number is not None and include_pr_number > 0:
            open_pr_numbers.append(include_pr_number)

        with reconciler._checkpoint_lock:
            reconciler._replace_repo_open_prs_locked(slug, open_pr_numbers)
            for pr_num, pr_head in pr_heads:
                reconciler._set_pr_head_locked(slug, pr_num, pr_head)
            if latest_updated > reconciler._checkpoint.last_seen_updated_at.get(slug, ""):
                reconciler._checkpoint.last_seen_updated_at[slug] = latest_updated

        return fresh_tuple, False, etag


def collect_live_shared_head_peer_verdicts(
    reconciler: Any,
    slug: str,
    primary_pr_number: int,
    head_sha: str,
    *,
    peer_snapshots: dict[int, PullRequestSnapshot] | None = None,
) -> tuple[list[GateVerdict], list[str]]:
    """Resolve ALL live open peer PRs sharing ``head_sha`` and evaluate each freshly.

    Uses ``GET /repos/{owner}/{repo}/commits/{head_sha}/pulls`` (O(1) live-fresh
    lookup requiring only ``pull_requests: read``) for normal unmerged feature
    commits. If GitHub returns any merged/closed PR or omits ``primary_pr_number``
    (which GitHub's ``/commits/{sha}/pulls`` endpoint does for commits already on
    the default branch), falls back to the authoritative open-PR inventory via
    ``_fetch_authoritative_open_pulls()`` so open PRs targeting release or
    maintenance branches are never omitted. Every discovered peer PR is fetched
    and revalidated live via ``get_pull_request``. Returns
    ``(peer_verdicts, incomplete_reasons)`` where any non-empty
    ``incomplete_reasons`` signals callers MUST withhold ``success`` (fail closed).
    """

    target_sha = head_sha.lower()
    try:
        associated_pulls = reconciler._client.list_pulls_for_commit(slug, target_sha)
    except _FATAL_AUTH_ERRORS:
        raise
    except (GitHubAPIError, GitHubAppAuthError) as exc:
        return [], [f"peer_discovery: {_transient_error_label(exc)}"]

    peer_nums_set: set[int] = set()
    has_non_open_or_merged = False
    primary_seen_open = False
    for pr in associated_pulls:
        pr_num = pr.get("number")
        if type(pr_num) is not int or pr_num <= 0:
            continue
        pr_state = str(pr.get("state") or "").lower()
        if pr_state != "open" or bool(pr.get("merged_at")):
            has_non_open_or_merged = True
            continue
        pr_head = str((pr.get("head") or {}).get("sha") or "").lower()
        if pr_head == target_sha:
            if pr_num == primary_pr_number:
                primary_seen_open = True
            else:
                peer_nums_set.add(pr_num)

    with reconciler._get_repo_inventory_lock(slug):
        cached_entry = reconciler._open_pulls_cache.get(slug)
        if cached_entry is not None:
            for pr in cached_entry[1]:
                pr_num = pr.get("number")
                if type(pr_num) is not int or pr_num <= 0 or pr_num == primary_pr_number:
                    continue
                if str(pr.get("state") or "").lower() != "open":
                    continue
                if str((pr.get("head") or {}).get("sha") or "").lower() == target_sha:
                    peer_nums_set.add(pr_num)

    if has_non_open_or_merged or not primary_seen_open:
        try:
            live_pulls, _, _ = reconciler._fetch_authoritative_open_pulls(
                slug, include_pr_number=primary_pr_number
            )
        except _FATAL_AUTH_ERRORS:
            raise
        except (GitHubAPIError, GitHubAppAuthError) as exc:
            return [], [f"peer_discovery: {_transient_error_label(exc)}"]
        for pr in live_pulls:
            pr_num = pr.get("number")
            if type(pr_num) is not int or pr_num <= 0 or pr_num == primary_pr_number:
                continue
            if str(pr.get("state") or "").lower() != "open":
                continue
            if str((pr.get("head") or {}).get("sha") or "").lower() == target_sha:
                peer_nums_set.add(pr_num)

    peer_verdicts: list[GateVerdict] = []
    incomplete_peers: list[str] = []
    for peer_num in sorted(peer_nums_set):
        try:
            peer_pr = reconciler._client.get_pull_request(slug, peer_num)
        except _FATAL_AUTH_ERRORS:
            raise
        except (GitHubAPIError, GitHubAppAuthError) as exc:
            incomplete_peers.append(f"#{peer_num}: {_transient_error_label(exc)}")
            continue
        if peer_pr is None:
            incomplete_peers.append(f"#{peer_num}: missing_snapshot")
            continue
        if str(peer_pr.get("state") or "").lower() != "open":
            reconciler._forget_open_pr(slug, peer_num)
            continue
        reconciler._remember_open_pr(slug, peer_num)
        live_peer_head = str((peer_pr.get("head") or {}).get("sha") or "").lower()
        if not live_peer_head:
            incomplete_peers.append(f"#{peer_num}: missing_head_sha")
            continue
        with reconciler._checkpoint_lock:
            reconciler._set_pr_head_locked(slug, peer_num, live_peer_head)
        if live_peer_head != target_sha:
            continue
        peer_verdict: GateVerdict | None = None
        peer_drifted = False
        for _peer_attempt in range(MAX_HEAD_RACE_RETRIES):
            peer_drifted = False
            peer_override_drifted = False
            try:
                peer_snapshot = reconciler._build_snapshot(slug, peer_pr)
                confirmed_peer = reconciler._client.get_pull_request(slug, peer_num)
                if (
                    peer_snapshot.invalid_gate_override_reason is None
                    and reconciler._gate_override_label
                    and peer_snapshot.owner_logins
                    and any(lbl.strip().lower() == reconciler._gate_override_label for lbl in peer_snapshot.labels)
                ):
                    peer_override_drifted = not has_exact_head_owner_gate_override(
                        reconciler._client.list_issue_timeline(slug, peer_num),
                        labels=peer_snapshot.labels,
                        head_sha=peer_snapshot.head_sha,
                        owner_logins=peer_snapshot.owner_logins,
                        override_label=reconciler._gate_override_label,
                        pr_author=peer_snapshot.author,
                        repo=peer_snapshot.repo,
                        allow_solo_org=_allow_solo_org(peer_snapshot.repo_policy, repo_owner_type=peer_snapshot.repo_owner_type),
                    )
            except _FATAL_AUTH_ERRORS:
                raise
            except (GitHubAPIError, GitHubAppAuthError) as exc:
                incomplete_peers.append(f"#{peer_num}: {_transient_error_label(exc)}")
                peer_verdict = None
                break
            if confirmed_peer is None:
                incomplete_peers.append(f"#{peer_num}: missing_snapshot")
                peer_verdict = None
                break
            if str(confirmed_peer.get("state") or "").lower() != "open":
                reconciler._forget_open_pr(slug, peer_num)
                peer_verdict = None
                break
            confirmed_peer_head = str((confirmed_peer.get("head") or {}).get("sha") or "").lower()
            if not confirmed_peer_head:
                incomplete_peers.append(f"#{peer_num}: missing_head_sha")
                peer_verdict = None
                break
            if confirmed_peer_head != target_sha:
                with reconciler._checkpoint_lock:
                    reconciler._set_pr_head_locked(slug, peer_num, confirmed_peer_head)
                peer_verdict = None
                break
            if peer_override_drifted or _pr_metadata_fingerprint(confirmed_peer) != _pr_metadata_fingerprint(peer_pr):
                peer_pr = confirmed_peer
                peer_drifted = True
                continue
            peer_verdict = reconciler._evaluator(peer_snapshot)
            if peer_verdict.state == "success" and peer_verdict.reasons == ("p2_round_limit_graduated",):
                peer_res = reconciler._maybe_log_p2_cap_followup(
                    peer_snapshot, confirmed_peer, verdict=peer_verdict, repo_mode="shadow",
                    publish_context=None, snapshot_policy_gen=0, dry_run=True,
                )
                if isinstance(peer_res, tuple):
                    peer_verdict = peer_res[1]
            break
        if peer_drifted:
            incomplete_peers.append(f"#{peer_num}: metadata_drifted")
            continue
        if peer_verdict is None:
            continue
        with reconciler._checkpoint_lock:
            reconciler._set_pr_verdict_locked(slug, peer_num, peer_verdict)
        if peer_snapshots is not None:
            peer_snapshots[peer_num] = peer_snapshot
        peer_verdicts.append(peer_verdict)
    return peer_verdicts, incomplete_peers


def fetch_cached_workflow_run(reconciler: Any, slug: str, rid: int) -> Mapping[str, Any] | None:
    with reconciler._workflow_meta_lock:
        if (ent := reconciler._workflow_meta_cache.get((slug, rid))) is not None and (ent[1] is None or reconciler._clock() < ent[1]):
            return ent[0]
    if (wf := policy_parity._safe_api(reconciler._client.get_workflow_run, slug, rid)) is not None:
        with reconciler._workflow_meta_lock:
            reconciler._workflow_meta_cache[(slug, rid)] = (wf, None)
            reconciler._workflow_meta_cache.move_to_end((slug, rid))
            if len(reconciler._workflow_meta_cache) > _MAX_WORKFLOW_META_CACHE_ENTRIES:
                reconciler._workflow_meta_cache.popitem(last=False)
    return wf


def build_snapshot(reconciler: Any, slug: str, pr_payload: Mapping[str, Any]) -> PullRequestSnapshot:
    pr_number = int(pr_payload["number"])
    head_obj = pr_payload.get("head") or {}
    base_obj = pr_payload.get("base") or {}
    repo_obj = base_obj.get("repo") or {}
    raw_repo_id = repo_obj.get("id")
    repo_id = raw_repo_id if type(raw_repo_id) is int and raw_repo_id > 0 else None
    default_branch = str(repo_obj.get("default_branch") or "")
    raw_repo_private = repo_obj.get("private")
    repo_private = raw_repo_private if type(raw_repo_private) is bool else None
    owner_obj = repo_obj.get("owner") if isinstance(repo_obj, Mapping) else None
    owner_login = str(owner_obj.get("login") or "").strip().lower() if isinstance(owner_obj, Mapping) else ""
    slug_owner = slug.split("/", 1)[0].lower() if "/" in slug else ""
    repo_owner_type = (
        str(owner_obj.get("type") or "").strip().lower()
        if isinstance(owner_obj, Mapping) and bool(slug_owner) and owner_login == slug_owner
        else ""
    )
    head_sha = str(head_obj.get("sha") or "").lower()
    labels = tuple(
        str(item.get("name") or "")
        for item in (pr_payload.get("labels") or [])
        if isinstance(item, Mapping) and item.get("name")
    )
    pr_author = str((pr_payload.get("user") or {}).get("login") or "")
    trusted_app_slugs_l, trusted_creators_l = validate_trusted_audit_identities(
        trusted_audit_app_slugs=reconciler._trusted_audit_app_slugs,
        trusted_audit_creators=reconciler._trusted_audit_creators,
    )
    is_trusted_cr = (
        (lambda r: _is_trusted_audit_check_run(
            r, pr_author=pr_author.strip().lower(),
            trusted_creators_lower=trusted_creators_l, trusted_app_slugs_lower=trusted_app_slugs_l,
        ))
        if trusted_app_slugs_l
        else None
    )
    check_runs, _ = policy_parity._expand_cross_pr_audit_check_runs(
        reconciler._client, slug, head_sha, reconciler._client.list_check_runs(slug, head_sha),
        pr_number=pr_number, is_trusted_check_run=is_trusted_cr,
        norm_lane=_normalize_audit_product_lane, raise_on_error=True,
    )
    commit_statuses = tuple(reconciler._client.list_commit_statuses(slug, head_sha))

    changed_files: tuple[ChangedFileMetadata, ...] | None = None
    changed_files_incomplete = False
    declared_changed_files = _as_non_negative_int(pr_payload.get("changed_files"))
    if reconciler._fetch_files_metadata:
        raw_files = reconciler._client.list_pull_files_metadata(slug, pr_number)
        parsed_files: list[ChangedFileMetadata] = []
        for item in raw_files:
            if not isinstance(item, Mapping) or not item.get("filename"):
                continue
            additions = item.get("additions")
            deletions = item.get("deletions")
            has_counts = _as_non_negative_int(additions) is not None and _as_non_negative_int(deletions) is not None
            raw_prev = item.get("previous_filename")
            previous_filename = raw_prev if isinstance(raw_prev, str) else ("" if raw_prev is not None else None)
            parsed_files.append(
                ChangedFileMetadata(
                    filename=str(item["filename"]),
                    status=str(item.get("status") or "modified").strip().lower(),
                    additions=additions if type(additions) is int and additions >= 0 else 0,
                    deletions=deletions if type(deletions) is int and deletions >= 0 else 0,
                    previous_filename=previous_filename,
                    has_line_counts=has_counts,
                )
            )
        # Fail closed when PR changed_files count is missing/invalid, exceeds GitHub's
        # 3,000-file API cap, or does not match the fetched changed-file inventory exactly.
        if (
            declared_changed_files is None
            or declared_changed_files > GITHUB_PULL_FILES_API_CAP
            or len(parsed_files) != declared_changed_files
        ):
            changed_files = None
            changed_files_incomplete = True
        else:
            changed_files = tuple(parsed_files)

    comments: tuple[Mapping[str, Any], ...] = ()
    if reconciler._fetch_comments_metadata:
        comments = tuple(reconciler._client.list_issue_comments(slug, pr_number))

    verified_check_workflows: dict[tuple[int, int], str] = {}
    verified_housekeeping_passing_workflows: dict[int, int | None] = {}
    verified_non_housekeeping_workflows: dict[int, int | None] = {}
    base_branch, pr_created_at = str(base_obj.get("ref") or "").strip(), str(pr_payload.get("created_at") or "").strip()
    pr_head_ref = str(head_obj.get("ref") or "").strip()
    pr_head_repo = head_obj.get("repo")
    pr_head_repo_ok = isinstance(pr_head_repo, Mapping) and pr_head_repo.get("id") == repo_id
    commit_pulls_cache: list[Sequence[Mapping[str, Any]] | None] = []
    hk_timeline_cache: list[Sequence[Mapping[str, Any]] | None] = []
    if reconciler._client.actions_read_enabled and repo_id is not None:
        hk_run_priority: dict[int, int] = {}
        for run in check_runs:
            run_sha = str(run.get("head_sha") or "").strip().lower()
            if run_sha and run_sha != head_sha:
                continue
            app_obj = run.get("app")
            if not isinstance(app_obj, Mapping) or str(app_obj.get("slug") or "").strip().lower() != "github-actions":
                continue
            if _INTERNAL_HOUSEKEEPING_CHECK_RE.fullmatch(str(run.get("name") or "").strip().lower()) is None:
                continue
            rid = _extract_actions_run_id(run, slug)
            if rid is None:
                continue
            suite_obj = run.get("check_suite")
            raw_run_suite = suite_obj.get("id") if isinstance(suite_obj, Mapping) else None
            run_st, run_conc = str(run.get("status") or "").lower(), str(run.get("conclusion") or "").lower()
            is_passing = run_st == "completed" and run_conc in PASSING_CHECK_CONCLUSIONS
            if not is_passing and (type(raw_run_suite) is not int or raw_run_suite <= 0):
                continue
            prio = 2 if is_passing else (0 if run_st == "completed" and run_conc in FAILING_CHECK_CONCLUSIONS else 1)
            if rid not in hk_run_priority or prio < hk_run_priority[rid]:
                hk_run_priority[rid] = prio
        # Prioritize failing/cancelled, then pending, then passing runs (newest-first per tier)
        # so >5 newer passing runs cannot starve verification of older non-passing runs.
        hk_run_ids = sorted(hk_run_priority, key=lambda rid: (hk_run_priority[rid], -rid))
        resolved_lookups = 0
        http_lookups = 0
        now_wf_ts = reconciler._clock()
        initial_rl = reconciler._client.last_rate_limit
        initial_remaining = initial_rl.remaining if initial_rl is not None and initial_rl.remaining is not None else None
        for rid in hk_run_ids:
            wf: Mapping[str, Any] | None = None
            cached = False
            with reconciler._workflow_meta_lock:
                entry = reconciler._workflow_meta_cache.get((slug, rid))
                if entry is not None:
                    cached_wf, expires_at = entry
                    if expires_at is not None and now_wf_ts >= expires_at:
                        reconciler._workflow_meta_cache.pop((slug, rid), None)
                    else:
                        wf = cached_wf
                        reconciler._workflow_meta_cache.move_to_end((slug, rid))
                        cached = True
            if not cached:
                if (
                    resolved_lookups >= _MAX_PUBLICATION_RUNS_PER_PR
                    or http_lookups >= _MAX_PUBLICATION_RUNS_PER_PR * 2
                    or not reconciler._has_housekeeping_lookup_headroom(http_lookups, initial_remaining=initial_remaining)
                ):
                    continue
                http_lookups += 1
                try:
                    wf = reconciler._client.get_workflow_run(slug, rid)
                except _FATAL_AUTH_ERRORS:
                    raise
                except (GitHubAPIError, GitHubAppAuthError) as exc:
                    if isinstance(exc, GitHubAPIError) and exc.status == 404:
                        with reconciler._workflow_meta_lock:
                            reconciler._workflow_meta_cache[(slug, rid)] = (None, reconciler._clock() + _WORKFLOW_META_404_TTL_SECONDS)
                            reconciler._workflow_meta_cache.move_to_end((slug, rid))
                            while len(reconciler._workflow_meta_cache) > _MAX_WORKFLOW_META_CACHE_ENTRIES:
                                reconciler._workflow_meta_cache.popitem(last=False)
                    continue
                resolved_lookups += 1
                with reconciler._workflow_meta_lock:
                    reconciler._workflow_meta_cache[(slug, rid)] = (wf, None)
                    reconciler._workflow_meta_cache.move_to_end((slug, rid))
                    while len(reconciler._workflow_meta_cache) > _MAX_WORKFLOW_META_CACHE_ENTRIES:
                        reconciler._workflow_meta_cache.popitem(last=False)
            if wf is None or wf.get("id") != rid:
                continue
            wf_repo = wf.get("repository")
            wf_repo_ok = isinstance(wf_repo, Mapping) and str(wf_repo.get("full_name") or "").lower() == slug and wf_repo.get("id") == repo_id
            wf_path = str(wf.get("path") or "").strip()
            wf_head_sha = str(wf.get("head_sha") or "").strip().lower()
            raw_wf_suite = wf.get("check_suite_id")
            wf_suite_id = raw_wf_suite if type(raw_wf_suite) is int and raw_wf_suite > 0 else None
            if not wf_repo_ok or not wf_path:
                continue
            if _INTERNAL_HOUSEKEEPING_WORKFLOW_RE.fullmatch(wf_path.lower()) is None:
                verified_non_housekeeping_workflows[rid] = wf_suite_id
                continue
            # Verified Code Mower housekeeping workflow: exclude passing checks from affirmative CI.
            verified_housekeeping_passing_workflows[rid] = wf_suite_id
            wf_event = str(wf.get("event") or "").strip().lower()
            event_ok = wf_event == "pull_request_target" or (
                wf_event == "pull_request"
                and _PULL_REQUEST_HOUSEKEEPING_WORKFLOW_RE.fullmatch(wf_path.lower()) is not None
                and isinstance(wf.get("head_repository"), Mapping)
                and wf["head_repository"].get("id") == repo_id
                and changed_files is not None and not changed_files_incomplete
                and not any(
                    e.filename.strip().lower() == wf_path.lower() or (e.previous_filename or "").strip().lower() == wf_path.lower()
                    for e in changed_files
                )
            )
            # Only default-branch pull_request_target runs with a positive check_suite_id bound
            # to this exact PR/HEAD can suppress pending/failing housekeeping check runs.
            if wf_suite_id is None or wf_head_sha != head_sha or not default_branch or base_branch != default_branch or not event_ok:
                continue
            wf_prs = wf.get("pull_requests")

            def _prt_base_ok(entry: Any) -> bool:
                if not isinstance(entry, Mapping):
                    return False
                b = entry.get("base")
                br = b.get("repo") if isinstance(b, Mapping) else None
                return isinstance(b, Mapping) and isinstance(br, Mapping) and str(b.get("ref") or "").strip() == default_branch and br.get("id") == repo_id

            wf_head_branch, wf_head_repo = str(wf.get("head_branch") or "").strip(), wf.get("head_repository")
            empty_prt_meta_ok = (
                wf_event == "pull_request_target" and isinstance(wf_prs, list) and not wf_prs
                and pr_head_repo_ok and bool(pr_head_ref) and wf_head_branch == pr_head_ref
                and isinstance(wf_head_repo, Mapping) and wf_head_repo.get("id") == repo_id
            )
            if empty_prt_meta_ok:
                if not commit_pulls_cache:
                    http_lookups += int(can_pull := reconciler._has_housekeeping_lookup_headroom(http_lookups, initial_remaining=initial_remaining))
                    commit_pulls_cache.append(policy_parity._safe_api(reconciler._client.list_pulls_for_commit, slug, head_sha) if can_pull else None)
                if commit_pulls_cache[0] and not hk_timeline_cache:
                    http_lookups += int(can_tl := reconciler._has_housekeeping_lookup_headroom(http_lookups, initial_remaining=initial_remaining))
                    hk_timeline_cache.append(policy_parity._safe_api(reconciler._client.list_issue_timeline, slug, pr_number) if can_tl else None)
                hk_bc = "__unknown__" if (not hk_timeline_cache or hk_timeline_cache[0] is None) else policy_parity.latest_base_change_timestamp(hk_timeline_cache[0])
                ep = commit_pulls_cache[0]
                source_ok = (
                    isinstance(ep, list) and len(ep) == 1 and _prt_base_ok(ep[0])
                    and ep[0].get("number") == pr_number
                    and isinstance(ep[0].get("head"), Mapping)
                    and str(ep[0]["head"].get("sha") or "").strip().lower() == head_sha
                    and policy_parity._wf_not_before_pr(wf.get("created_at"), pr_created_at)
                    and policy_parity._after_base_change({"created_at": str(wf.get("created_at") or "")}, hk_bc)
                )
            else:
                source_ok = (
                    isinstance(wf_prs, list) and bool(wf_prs) and all(_prt_base_ok(entry) for entry in wf_prs)
                    and any(
                        entry.get("number") == pr_number and isinstance(entry.get("head"), Mapping)
                        and str(entry["head"].get("sha") or "").strip().lower() == head_sha
                        for entry in wf_prs
                    )
                )
            if source_ok:
                verified_check_workflows[(rid, wf_suite_id)] = wf_path

    base_sha = str(base_obj.get("sha") or "").strip().lower()
    repo_policy = reconciler._resolve_repo_policy(slug, default_branch, repo_private=repo_private)
    eff_owners = policy_parity.merge_decision_authorities(reconciler._owner_logins, repo_policy.owner_logins if repo_policy is not None else ())
    eff_auth = (
        reconciler._decision_authorities
        if reconciler._decision_authorities_override
        else (
            policy_parity.merge_decision_authorities(policy_parity.cm_decisions.decision_authorities_from_env(raw_ov))
            if (raw_ov := os.environ.get("CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE", "").strip())
            else policy_parity.merge_decision_authorities(repo_policy.decision_authorities if repo_policy is not None else (), reconciler._decision_authorities, eff_owners)
        )
    )
    base_touched = (
        None
        if (changed_files is None or changed_files_incomplete)
        else frozenset(p.strip().lower() for e in changed_files for p in ((e.filename, e.previous_filename) if e.previous_filename else (e.filename,)) if p.strip())
    )
    hist_wf_runs: dict[int, Mapping[str, Any] | None] = {}
    hist_commit_pulls: dict[str, Any] = {}
    hist_lookups = [0]

    def _verify_hist_hk(run_obj: Mapping[str, Any], target_sha: str, touched: frozenset[str] | None) -> tuple[str | None, bool, bool]:
        if repo_id is None or (rid := _extract_actions_run_id(run_obj, slug)) is None:
            return None, False, False
        sid = run_obj["check_suite"].get("id") if isinstance(run_obj.get("check_suite"), Mapping) else None
        wf = hist_wf_runs[rid] if rid in hist_wf_runs else (hist_wf_runs.setdefault(rid, reconciler._fetch_cached_workflow_run(slug, rid)) if len(hist_wf_runs) < 48 else None)
        if wf is None or wf.get("id") != rid:
            return None, False, False
        is_empty_prt = str(wf.get("event") or "").strip().lower() == "pull_request_target" and isinstance(wf.get("pull_requests"), list) and not wf.get("pull_requests")
        if is_empty_prt and target_sha not in hist_commit_pulls:
            can_pull = reconciler._has_housekeeping_lookup_headroom(hist_lookups[0], initial_remaining=None)
            hist_lookups[0] += int(can_pull)
            hist_commit_pulls[target_sha] = policy_parity._safe_api(reconciler._client.list_pulls_for_commit, slug, target_sha) if can_pull else None
        cp = hist_commit_pulls.get(target_sha) if is_empty_prt else None
        if is_empty_prt and cp and not hk_timeline_cache:
            can_tl = reconciler._has_housekeeping_lookup_headroom(hist_lookups[0], initial_remaining=None)
            hist_lookups[0] += int(can_tl)
            hk_timeline_cache.append(policy_parity._safe_api(reconciler._client.list_issue_timeline, slug, pr_number) if can_tl else None)
        hk_bc = ("__unknown__" if (not hk_timeline_cache or hk_timeline_cache[0] is None) else policy_parity.latest_base_change_timestamp(hk_timeline_cache[0])) if is_empty_prt else ""
        return policy_parity.classify_housekeeping_workflow(
            wf, slug=slug, repo_id=repo_id, pr_number=pr_number, target_sha=target_sha,
            default_branch=default_branch, base_branch=base_branch,
            run_suite_id=sid if type(sid) is int and sid > 0 else None, touched_paths=touched,
            hk_wf_re=_INTERNAL_HOUSEKEEPING_WORKFLOW_RE, pr_hk_wf_re=_PULL_REQUEST_HOUSEKEEPING_WORKFLOW_RE,
            head_ref=pr_head_ref if pr_head_repo_ok else "", commit_pulls=cp,
            latest_base_change_at=hk_bc, pr_created_at=pr_created_at,
        )

    owner_approved = False
    owner_changes_requested = False
    invalid_gate_override_reason: str | None = None
    reviews: Sequence[Mapping[str, Any]] = ()
    if eff_owners:
        reviews = reconciler._client.list_pull_reviews(slug, pr_number)
        owner_approved = has_exact_head_owner_approval(reviews, head_sha=head_sha, owner_logins=eff_owners)
        owner_changes_requested = _has_owner_changes_requested(reviews, owner_logins=eff_owners)
    ci_cr = [
        r for r in check_runs
        if not ((rs := str(r.get("head_sha") or "").strip().lower()) and rs != head_sha)
        and not _is_internal_code_mower_check(
            str(r.get("name") or "").strip(),
            app_slug=(str(r["app"].get("slug") or "") if isinstance(r.get("app"), Mapping) else None),
            is_check_run=True,
            verified_workflow_path=(
                verified_check_workflows.get((rid, sid))
                if (rid := _extract_actions_run_id(r, slug)) is not None and isinstance(cs := r.get("check_suite"), Mapping) and type(sid := cs.get("id")) is int
                else None
            ),
        )
    ]
    ci_st: dict[str, str] = {}
    for st in commit_statuses:
        sctx = str(st.get("context") or "").strip()
        if not _is_internal_code_mower_check(sctx, is_check_run=False) and sctx not in ci_st:
            ci_st[sctx] = str(st.get("state") or "").lower()
    ci_required = True if repo_policy is None else repo_policy.ci_required
    head_ci_ok = (
        all(str(r.get("status") or "").lower() == "completed" and str(r.get("conclusion") or "").lower() in PASSING_CHECK_CONCLUSIONS for r in ci_cr)
        and all(s == "success" for s in ci_st.values())
        and (
            not ci_required
            or any(str(r.get("conclusion") or "").lower() == "success" for r in ci_cr)
            or any(s == "success" for s in ci_st.values())
        )
    )
    can_collect_p2 = bool(
        head_ci_ok and repo_policy is not None and repo_policy.p2_round_limit is not None
        and repo_policy.p2_round_limit <= 48 and (repo_private is False or reconciler._p2_diff_provider is not None)
    )
    has_dec_c = bool(
        eff_auth and any(
            policy_parity.cm_decisions.decision_comment_is_trusted(c, authorities=eff_auth)
            and policy_parity.cm_decisions.DECISION_MARKER_RE.search(str(c.get("body") or ""))
            for c in comments if isinstance(c, Mapping)
        )
    )
    control_plane_decisions: tuple[Mapping[str, Any], ...] = ()
    if (store := reconciler.state_store) is not None and policy_parity._EXACT_SHA40_RE.fullmatch(head_sha):
        try:
            control_plane_decisions = tuple(store.list_control_plane_decisions(slug, pr_number, head_sha))
        except (GateStateStoreError, sqlite3.Error):
            control_plane_decisions = ()
    has_any_dec = has_dec_c or bool(control_plane_decisions)
    head_cr_map = (
        policy_parity._latest_trusted_check_runs(
            check_runs, target_sha=head_sha, is_trusted_check_run=is_trusted_cr,
            norm_lane=_normalize_audit_product_lane, expected_pr_number=pr_number,
        )
        if (can_collect_p2 and is_trusted_cr is not None)
        else {}
    )

    def _is_p2_cr(ln: str, r: Mapping[str, Any]) -> bool:
        rows = policy_parity.parse_check_run_findings(
            r, expected_lane=ln, expected_pr_number=pr_number, norm_lane=_normalize_audit_product_lane
        )
        return rows is not None and (c := policy_parity._p2_counts_from_rows(rows))[:2] == (0, 0) and c[2] > 0

    def _is_hard_cr(ln: str, r: Mapping[str, Any]) -> bool:
        return not (str(r.get("status") or "").lower() == "completed" and str(r.get("conclusion") or "").lower() == "success") and not _is_p2_cr(ln, r)

    hard_blk = not has_any_dec and any(_is_hard_cr(ln, r) for (_s, ln), (_k, r) in head_cr_map.items())
    has_blocked_cr = bool(head_cr_map and not hard_blk and any(_is_p2_cr(ln, r) for (_s, ln), (_k, r) in head_cr_map.items()))
    timeline: Sequence[Mapping[str, Any]] = ()
    if reconciler._gate_override_label and any(lbl.strip().lower() == reconciler._gate_override_label for lbl in labels):
        if not eff_owners:
            invalid_gate_override_reason = "gate_override_owner_unconfigured"
        else:
            timeline = reconciler._client.list_issue_timeline(slug, pr_number)
            if has_exact_head_owner_gate_override(
                timeline, labels=labels, head_sha=head_sha, owner_logins=eff_owners,
                override_label=reconciler._gate_override_label, pr_author=pr_author, repo=slug,
                allow_solo_org=_allow_solo_org(repo_policy, repo_owner_type=repo_owner_type),
            ):
                if not owner_changes_requested:
                    owner_approved = True
            else:
                invalid_gate_override_reason = "gate_override_invalid_or_stale"
    elif (
        has_blocked_cr
        or has_any_dec
        or any(
            str(((c.get("user") or {}).get("login")) or "").strip().lower()
            in {
                a for raw in (*reconciler._trusted_audit_creators, getattr(reconciler._client, "status_creator_login", None) or "", *eff_owners)
                if (a := str(raw).strip().lower()) and a not in policy_parity._FORBIDDEN_GRAD_AUTHORS
            }
            and policy_parity.p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX in str(c.get("body") or "")
            for c in comments if isinstance(c, Mapping)
        )
    ):
        timeline = reconciler._client.list_issue_timeline(slug, pr_number)
    latest_base_change_at = policy_parity.latest_base_change_timestamp(timeline)
    if has_blocked_cr and has_any_dec:
        head_decs = (
            *policy_parity.collect_trusted_decisions(
                comments, authorities=eff_auth, owner_authorities=eff_owners, head_sha=head_sha,
                pr_author=pr_author, base_ref=base_branch, base_sha=base_sha,
                latest_base_change_at=latest_base_change_at,
                allow_solo_owner_self=_has_recognized_agent_builder_provenance(labels),
                repo_owner=slug.split("/", 1)[0].lower() if "/" in slug else "",
                allow_solo_org=_allow_solo_org(repo_policy, repo_owner_type=repo_owner_type),
            )[0],
            *policy_parity.collect_control_plane_decisions_from_entries(
                control_plane_decisions, repo=slug, pr_number=pr_number, head_sha=head_sha,
                owner_changes_requested=owner_changes_requested, latest_base_change_at=latest_base_change_at,
                authorities=eff_auth, owner_authorities=eff_owners, pr_author=pr_author,
                allow_solo_owner_self=_has_recognized_agent_builder_provenance(labels),
                allow_solo_org=_allow_solo_org(repo_policy, repo_owner_type=repo_owner_type),
                decision_authorities_override=bool(reconciler._decision_authorities_override or os.environ.get("CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE", "").strip()),
            )[0],
        )
        if any(
            _is_hard_cr(ln, r) and not policy_parity.is_blocked_check_run_waived(
                r, lane=ln, pr_number=pr_number, head_sha=head_sha, decision_records=head_decs,
                norm_lane=_normalize_audit_product_lane, latest_base_change_at=latest_base_change_at,
            )
            for (_s, ln), (_k, r) in head_cr_map.items()
        ):
            has_blocked_cr = False
        else:
            has_blocked_cr = any(
                _is_p2_cr(ln, r) and not policy_parity.is_blocked_check_run_waived(
                    r, lane=ln, pr_number=pr_number, head_sha=head_sha, decision_records=head_decs,
                    norm_lane=_normalize_audit_product_lane, latest_base_change_at=latest_base_change_at,
                )
                for (_s, ln), (_k, r) in head_cr_map.items()
            )
    p2_round_diffs: dict[tuple[str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]]] = {}
    p2_round_ci_passed: dict[str, bool] = {}
    p2_historical_check_runs: tuple[Mapping[str, Any], ...] = ()
    collect_below = bool(reconciler._gate_event_emitter and not reconciler._dry_run)
    if is_trusted_cr is not None and has_blocked_cr:
        p2_round_diffs, p2_round_ci_passed, p2_historical_check_runs = policy_parity.collect_check_run_p2_history_evidence(
            reconciler._client, slug, pr_number=pr_number, head_sha=head_sha, base_branch=base_branch,
            repo_private=repo_private, labels=labels, check_runs=check_runs, timeline=timeline,
            repo_policy=repo_policy, is_trusted_check_run=is_trusted_cr,
            is_internal_check=_is_internal_code_mower_check, housekeeping_re=_INTERNAL_HOUSEKEEPING_CHECK_RE,
            passing_conclusions=PASSING_CHECK_CONCLUSIONS, norm_builder=_normalize_audit_lane,
            norm_product=_normalize_audit_product_lane, recognized_builders=RECOGNIZED_BUILDER_LANES,
            verify_hk=_verify_hist_hk if reconciler._client.actions_read_enabled else None,
            base_touched_paths=base_touched, diff_provider=reconciler._p2_diff_provider,
            latest_base_change_at=latest_base_change_at, current_ci_passed=head_ci_ok,
            collect_below_limit=collect_below,
        )

    external_bot_verified = False
    if (
        _has_external_bot_label(labels) and _verified_external_bot_pr_author(pr_payload) is not None
        and reconciler._client.profile.allows_pr_ops and type(exp_c := pr_payload.get("commits")) is int and exp_c >= 1
    ):
        try:
            ext_commits = reconciler._client.list_pull_commits(slug, pr_number)
            ext_shas = [
                s for row in ext_commits
                if isinstance(row, Mapping) and policy_parity._FULL_SHA_RE.fullmatch(s := str(row.get("sha") or "").strip().lower())
            ]
            if (
                len(ext_commits) == exp_c and len(ext_shas) == exp_c and len(set(ext_shas)) == exp_c
                and ext_shas[-1] == head_sha.lower()
                and all(isinstance(row, Mapping) and isinstance(row.get("commit"), Mapping) and isinstance(row["commit"].get("message"), str) for row in ext_commits)
            ):
                external_bot_verified = pr_ops_parity.lineage_core.is_verified_external_bot_pr(
                    pr_author,
                    commit_messages=tuple(row["commit"]["message"] for row in ext_commits),
                    commit_authors=tuple(_verified_external_bot_commit_author(row) for row in ext_commits),
                )
        except _FATAL_AUTH_ERRORS:
            raise
        except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, ValueError, pr_ops_parity.lineage_core.ContractError):
            external_bot_verified = False

    additions = _as_non_negative_int(pr_payload.get("additions"))
    deletions = _as_non_negative_int(pr_payload.get("deletions"))
    return PullRequestSnapshot(
        repo=slug, repo_id=repo_id, pr_number=pr_number, head_sha=head_sha,
        state=str(pr_payload.get("state") or "open").lower(), draft=bool(pr_payload.get("draft", False)),
        author=str((pr_payload.get("user") or {}).get("login") or ""), labels=labels,
        head_ref=str(head_obj.get("ref") or ""), base_ref=str(base_obj.get("ref") or ""),
        updated_at=str(pr_payload.get("updated_at") or ""), default_branch=default_branch,
        changed_files=changed_files, changed_files_incomplete=changed_files_incomplete,
        check_runs=check_runs, commit_statuses=commit_statuses, comments=comments,
        actions_read_enabled=reconciler._client.actions_read_enabled, owner_approved=owner_approved,
        reviews=tuple(reviews) if eff_owners else None, invalid_gate_override_reason=invalid_gate_override_reason,
        gate_override_label=reconciler._gate_override_label, verified_check_workflows=verified_check_workflows,
        verified_housekeeping_passing_workflows=verified_housekeeping_passing_workflows,
        verified_non_housekeeping_workflows=verified_non_housekeeping_workflows,
        repo_private=repo_private, repo_owner_type=repo_owner_type,
        additions=additions, deletions=deletions, changed_files_count=declared_changed_files,
        pr_changed_lines=additions + deletions if additions is not None and deletions is not None else None,
        pr_changed_files=declared_changed_files, repo_policy=repo_policy,
        decision_authorities=eff_auth, decision_authorities_override=reconciler._decision_authorities_override,
        owner_logins=eff_owners, owner_changes_requested=owner_changes_requested,
        base_sha=base_sha, latest_base_change_at=latest_base_change_at,
        app_bot_login=getattr(reconciler._client, "status_creator_login", None) or "",
        p2_round_diffs=p2_round_diffs, p2_round_ci_passed=p2_round_ci_passed,
        p2_historical_check_runs=p2_historical_check_runs, external_bot_verified=external_bot_verified,
        pr_title=sanitize_pr_title(pr_payload.get("title")),
        control_plane_decisions=control_plane_decisions,
    )


__all__ = [
    "GITHUB_PULL_FILES_API_CAP",
    "_MAX_PUBLICATION_RUNS_PER_PR",
    "_MAX_WORKFLOW_META_CACHE_ENTRIES",
    "_WORKFLOW_META_404_TTL_SECONDS",
    "_pr_metadata_fingerprint",
    "build_snapshot",
    "collect_live_shared_head_peer_verdicts",
    "fetch_authoritative_open_pulls",
    "fetch_cached_workflow_run",
]
