"""Background polling sweeper, rate-limit scheduler, and worker-heartbeat emitter.

Extracted from ``reconciler.py`` as part of the v4.0 Reconciler pipeline
decomposition. This module MUST NOT import ``reconciler.py`` (zero circular
imports); all collaborator calls go through the passed ``reconciler`` runtime
handle or leaf modules (``auth``, ``client``, ``dispatcher``, ``gate_events``,
``models``, ``runtime``).
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from .. import builder_lineage
from .auth import (
    GitHubAppAuthError,
    InstallationPermissionError,
    InstallationRevokedError,
    MutationsHaltedError,
    OwnerActionDiagnostic,
    RepositoryNotAllowedError,
    normalize_repo_slug,
)
from .client import GitHubAPIError
from .dispatcher import ReconciliationTask, TaskDispatchError, _utc_iso
from .gate_events import _WORKER_ID_RE as _GATE_EVENT_WORKER_ID_RE
from .models import PollSweepReport, PrReconcileResult, RepoPollResult
from .runtime import _transient_error_label

if TYPE_CHECKING:
    from .state_store import GateStateStore

ESTIMATED_REQUESTS_PER_PR = 8
DEFAULT_INSTALLATION_HOURLY_LIMIT = 5000
POLL_QUOTA_BUDGET_RATIO = 0.70
POLL_WEBHOOK_RESERVE_RATIO = 0.15
DEFAULT_WORKER_HEARTBEAT_INTERVAL_SECONDS = 60.0
MAX_WORKER_HEARTBEAT_THROTTLE_ENTRIES = 2048
MAX_ADAPTIVE_POLL_INTERVAL_SECONDS = 1800

LOGGER = logging.getLogger(__name__)


def _public_worker_id(worker_id: str, host: str) -> str:
    """Pseudonymize hostname-derived, hostless, or non-wire-safe worker IDs."""
    wid, raw_host = worker_id.strip(), host.strip()
    if not raw_host or _GATE_EVENT_WORKER_ID_RE.fullmatch(wid) is None:
        return f"worker-{hashlib.sha256(wid.encode('utf-8')).hexdigest()[:16]}"
    norm_host = re.sub(r"\.{2,}", ".", re.sub(r"[^A-Za-z0-9._-]+", "-", raw_host)).strip("._-").lower()
    norm_prefix = norm_host[:96].rstrip("._-")
    short_host = norm_host.split(".", 1)[0]
    wid_l = wid.lower()
    if (
        wid_l == raw_host.lower()
        or (norm_prefix and norm_prefix in wid_l)
        or (
            len(short_host) >= 3
            and (wid_l == short_host or wid_l.startswith((f"{short_host}-", f"{short_host}.")))
        )
    ):
        return f"worker-{hashlib.sha256(wid.encode('utf-8')).hexdigest()[:16]}"
    return wid


def _active_installation_ids(reconciler: Any) -> tuple[int, ...]:
    tp = getattr(reconciler._client, "token_provider", None)
    if tp is None:
        return ()
    raw_ids: list[int] = []
    if callable(fn := getattr(tp, "installation_ids", None)):
        raw_ids.extend(i for i in fn() if type(i) is int and i > 0)
    if (
        type(cfg_iid := getattr(getattr(tp, "config", None), "installation_id", None)) is int
        and cfg_iid > 0
    ):
        raw_ids.append(cfg_iid)
    is_halted = getattr(tp, "is_halted_for", None)
    return tuple(sorted({i for i in raw_ids if not (callable(is_halted) and is_halted(installation_id=i))}))


def emit_worker_heartbeats(
    reconciler: Any,
    *,
    worker_id: str | None = None,
    state_store: GateStateStore | None = None,
) -> int:
    """Emit throttled signed ``worker_heartbeat`` gate events for active workers."""
    store = state_store if state_store is not None else reconciler._state_store
    if reconciler._gate_event_emitter is None or reconciler._dry_run or store is None:
        return 0
    try:
        if not (active_iids := reconciler._active_installation_ids()):
            return 0
        now_ts = reconciler._clock()
        if not (workers := store.list_workers(now=now_ts)):
            return 0
        queued_count = min(
            10_000,
            max(0, int((store.queue_summary(now=now_ts).get("counts") or {}).get("queued", 0))),
        )
        event_at, emitted = _utc_iso(now_ts), 0
        for worker in workers:
            wid = str(worker.get("worker_id") or "").strip()
            if worker.get("stale") is True or not wid or (worker_id is not None and wid != worker_id):
                continue
            pub_wid = _public_worker_id(wid, str(worker.get("host") or ""))
            raw_lh = worker.get("lane_health")
            lane_health = (
                dict(raw_lh)
                if isinstance(raw_lh, Mapping) and raw_lh
                else {str(ln): "healthy" for ln in (worker.get("lanes") or ()) if isinstance(ln, str) and ln}
            )
            active_count = min(
                1000,
                max(0, int(worker.get("in_flight_jobs", 0) or 0), int(worker.get("active_jobs", 0) or 0)),
            )
            cli_version = str(worker.get("version") or "").strip()
            for iid in active_iids:
                key = (iid, pub_wid)
                with reconciler._worker_heartbeat_lock:
                    prev = reconciler._worker_heartbeat_last_emitted.get(key)
                    if prev is not None and (now_ts - prev) < reconciler._worker_heartbeat_interval_seconds:
                        continue
                    reconciler._worker_heartbeat_last_emitted[key] = now_ts
                    reconciler._worker_heartbeat_last_emitted.move_to_end(key)
                    while len(reconciler._worker_heartbeat_last_emitted) > MAX_WORKER_HEARTBEAT_THROTTLE_ENTRIES:
                        reconciler._worker_heartbeat_last_emitted.popitem(last=False)
                if reconciler._gate_event_emitter.emit_worker_heartbeat(
                    installation_id=iid,
                    worker_id=pub_wid,
                    cli_version=cli_version,
                    lane_health=lane_health,
                    active_count=active_count,
                    queued_count=queued_count,
                    event_at=event_at,
                ):
                    emitted += 1
                else:
                    with reconciler._worker_heartbeat_lock:
                        if reconciler._worker_heartbeat_last_emitted.get(key) == now_ts:
                            if prev is None:
                                reconciler._worker_heartbeat_last_emitted.pop(key, None)
                            else:
                                reconciler._worker_heartbeat_last_emitted[key] = prev
        return emitted
    except Exception as exc:
        LOGGER.warning("Worker heartbeat event emission failed (%s)", type(exc).__name__)
        return 0


def _pollable_repositories(reconciler: Any) -> tuple[str, ...]:
    """Return concrete repositories eligible for polling (never literal ``owner/*``)."""
    allowlist = reconciler._client.allowlist
    tp = getattr(reconciler._client, "token_provider", None)
    ordered = list(tp.known_repositories()) if callable(getattr(tp, "known_repositories", None)) else list(allowlist.concrete_repositories)
    seen = set(ordered)
    with reconciler._checkpoint_lock:
        observed = sorted(reconciler._checkpoint.open_prs_by_repo)
    for raw in observed:
        if raw not in seen and allowlist.contains(raw):
            slug = normalize_repo_slug(raw)
            if slug not in seen:
                seen.add(slug)
                ordered.append(slug)
    return tuple(ordered)


def recommended_poll_interval_seconds(reconciler: Any, base_interval_seconds: int = 120) -> int:
    """Compute an adaptive poll interval bounded to stay inside installation rate limits."""

    base = max(10, int(base_interval_seconds))
    pollable = _pollable_repositories(reconciler)
    with reconciler._checkpoint_lock:
        open_pr_count = sum(
            len(prs) for prs in reconciler._checkpoint.open_prs_by_repo.values()
        )
    repo_count = max(1, len(pollable))
    sweep_cost = max(1, repo_count + open_pr_count * ESTIMATED_REQUESTS_PER_PR)

    rls = [
        rl
        for r in pollable
        if not reconciler._client.token_provider.is_halted_for(repo=r)
        and (rl := reconciler._client.last_rate_limit_for(r)) is not None
    ]
    rate_limit = (
        max(rls, key=lambda rl: rl.remaining if rl.remaining is not None else -1)
        if rls
        else reconciler._client.last_rate_limit
    )
    hourly_limit = (
        rate_limit.limit
        if rate_limit is not None and rate_limit.limit is not None and rate_limit.limit > 0
        else DEFAULT_INSTALLATION_HOURLY_LIMIT
    )
    hourly_budget = max(1.0, hourly_limit * POLL_QUOTA_BUDGET_RATIO)
    steady_interval = int(math.ceil((3600.0 * sweep_cost) / hourly_budget))

    headroom_interval = base
    if rate_limit is not None and rate_limit.remaining is not None:
        now_ts = reconciler._clock()
        seconds_to_reset = (
            max(60.0, rate_limit.reset_at - now_ts)
            if rate_limit.reset_at is not None
            else 3600.0
        )
        reserve = min(500, max(1, int(hourly_limit * POLL_WEBHOOK_RESERVE_RATIO)))
        usable_remaining = rate_limit.remaining - reserve
        if usable_remaining <= 0:
            headroom_interval = int(math.ceil(seconds_to_reset))
        else:
            headroom_interval = int(
                math.ceil((seconds_to_reset * sweep_cost) / usable_remaining)
            )

    adaptive = max(steady_interval, headroom_interval)
    return max(base, min(MAX_ADAPTIVE_POLL_INTERVAL_SECONDS, adaptive))


def compute_sweep_pr_budget(reconciler: Any, repo: str | None = None) -> int | None:
    """Return max PRs allowed to reconcile in this sweep based on live rate-limit headroom."""

    rate_limit = reconciler._client.last_rate_limit_for(repo)
    if rate_limit is None or rate_limit.remaining is None:
        return None
    hourly_limit = (
        rate_limit.limit
        if rate_limit.limit is not None and rate_limit.limit > 0
        else DEFAULT_INSTALLATION_HOURLY_LIMIT
    )
    reserve = min(500, max(1, int(hourly_limit * POLL_WEBHOOK_RESERVE_RATIO)))
    usable = max(0, rate_limit.remaining - reserve)
    return usable // ESTIMATED_REQUESTS_PER_PR


def has_housekeeping_lookup_headroom(
    reconciler: Any,
    uncached_lookups: int,
    *,
    initial_remaining: int | None,
) -> bool:
    """Reserve webhook + current-PR reconciliation quota before optional housekeeping lookups."""

    rate_limit = reconciler._client.last_rate_limit
    if rate_limit is None or rate_limit.remaining is None:
        return True
    hourly_limit = (
        rate_limit.limit
        if rate_limit.limit is not None and rate_limit.limit > 0
        else DEFAULT_INSTALLATION_HOURLY_LIMIT
    )
    reserve = min(500, max(1, int(hourly_limit * POLL_WEBHOOK_RESERVE_RATIO)))
    effective_remaining = rate_limit.remaining
    if initial_remaining is not None:
        effective_remaining = min(effective_remaining, initial_remaining - uncached_lookups)
    allowlisted = _pollable_repositories(reconciler)
    with reconciler._checkpoint_lock:
        inventoried_repos = sum(
            1 for r in allowlisted if r in reconciler._checkpoint.open_prs_by_repo
        )
        inventoried_pr_count = sum(
            len(reconciler._checkpoint.open_prs_by_repo[r])
            for r in allowlisted
            if r in reconciler._checkpoint.open_prs_by_repo
        )
        uninventoried_repos = len(allowlisted) - inventoried_repos
    repo_count = max(1, len(allowlisted))
    est_prs_per_uninventoried = (
        max(1, math.ceil(inventoried_pr_count / inventoried_repos))
        if inventoried_repos > 0
        else 1
    )
    estimated_pr_count = max(
        1,
        inventoried_pr_count + uninventoried_repos * est_prs_per_uninventoried,
    )
    reconciliation_reserve = max(
        ESTIMATED_REQUESTS_PER_PR,
        repo_count + estimated_pr_count * ESTIMATED_REQUESTS_PER_PR,
    )
    return (effective_remaining - reserve) > reconciliation_reserve


def poll_once(
    reconciler: Any,
    repos: Sequence[str] | None = None,
    *,
    force: bool = False,
) -> PollSweepReport:
    """Run one deterministic polling reconciliation sweep over allowlisted repositories."""

    if repos is None:
        target_repos = _pollable_repositories(reconciler)
    else:
        validated: list[str] = []
        for raw_repo in repos:
            slug = normalize_repo_slug(raw_repo)
            if not reconciler._client.allowlist.contains(slug):
                raise RepositoryNotAllowedError(
                    f"requested poll repository {slug!r} is outside the allowlist"
                )
            if slug not in validated:
                validated.append(slug)
        target_repos = tuple(validated)

    if not force and len(target_repos) > 1:
        with reconciler._checkpoint_lock:
            offset = reconciler._repo_poll_cursor % len(target_repos)
            reconciler._repo_poll_cursor = (offset + 1) % len(target_repos)
        target_repos = target_repos[offset:] + target_repos[:offset]

    repo_results: list[RepoPollResult] = []
    observed_at = _utc_iso(reconciler._clock())
    sweep_pr_budget_by_scope: dict[int | str, int | None] = {}
    reconciled_by_scope: dict[int | str, int] = {}

    for slug in target_repos:
        if reconciler._client.token_provider.is_halted_for(repo=slug):
            repo_results.append(
                RepoPollResult(
                    repo=slug,
                    status="halted",
                    not_modified=False,
                    etag=None,
                    open_pr_count=0,
                    owner_action=reconciler._client.token_provider.owner_action_for(repo=slug),
                )
            )
            if reconciler._client.token_provider.is_halted:
                break
            continue

        try:
            pulls, not_modified, etag = reconciler._fetch_authoritative_open_pulls(
                slug,
                force=force,
            )
        except (
            InstallationRevokedError,
            InstallationPermissionError,
            MutationsHaltedError,
        ) as exc:
            repo_results.append(
                RepoPollResult(
                    repo=slug,
                    status="halted",
                    not_modified=False,
                    etag=None,
                    open_pr_count=0,
                    owner_action=exc.diagnostic,
                )
            )
            if reconciler._client.token_provider.is_halted:
                break
            continue
        except RepositoryNotAllowedError:
            raise
        except (GitHubAPIError, GitHubAppAuthError) as exc:
            # Isolate transient repo-level API, rate-limit, or 5xx/network token-exchange
            # failures so remaining repositories still converge.
            repo_results.append(
                RepoPollResult(
                    repo=slug,
                    status="error",
                    not_modified=False,
                    etag=None,
                    open_pr_count=0,
                    error=_transient_error_label(exc),
                )
            )
            continue

        with reconciler._checkpoint_lock:
            reconciler._checkpoint.last_poll_at[slug] = _utc_iso(reconciler._clock())
        target_prs: list[tuple[int, str, str, int | None]] = []
        for pr in pulls:
            pr_num = pr.get("number")
            if type(pr_num) is not int or pr_num <= 0:
                continue
            pr_head = str((pr.get("head") or {}).get("sha") or "").lower()
            pr_updated_at = str(pr.get("updated_at") or "")
            base_repo = (pr.get("base") or {}).get("repo") or {}
            raw_repo_id = base_repo.get("id")
            pr_repo_id = raw_repo_id if type(raw_repo_id) is int and raw_repo_id > 0 else None
            target_prs.append((pr_num, pr_head, pr_updated_at, pr_repo_id))

        now_sweep_ts = reconciler._clock()
        if not force and len(target_prs) > 1:
            with reconciler._checkpoint_lock:
                freshness_snapshot = {
                    pr_num: reconciler._pr_poll_freshness.get(f"{slug}#{pr_num}")
                    for pr_num, _h, _u, _r in target_prs
                }

            def _poll_priority(
                entry: tuple[int, str, str, int | None],
                freshness_map: Mapping[int, tuple[str, str, str, float] | None] = freshness_snapshot,
            ) -> tuple[int, float, int]:
                p_num, _p_head, _p_upd, _p_rid = entry
                fresh = freshness_map.get(p_num)
                if fresh is None:
                    return (0, 0.0, p_num)
                _prev_head, _prev_upd, _prev_state, last_ts = fresh
                # Every previously attempted due PR (changed, pending, error, or overdue
                # success) competes strictly oldest-first so frequently updated PRs can
                # never starve overdue reconciliations under tight budgets.
                return (1, last_ts, p_num)

            target_prs.sort(key=_poll_priority)

        scope = reconciler._client.token_provider.mapped_installation_id(slug) or slug
        if not force and scope not in sweep_pr_budget_by_scope:
            sweep_pr_budget_by_scope[scope] = reconciler._compute_sweep_pr_budget(slug)
        pr_results: list[PrReconcileResult] = []
        halted_diag: OwnerActionDiagnostic | None = None

        for pr_num, pr_head, pr_updated_at, pr_repo_id in target_prs:
            if not force:
                with reconciler._checkpoint_lock:
                    fresh = reconciler._pr_poll_freshness.get(f"{slug}#{pr_num}")
                if fresh is not None and reconciler._settled_pr_refresh_ttl_seconds > 0:
                    prev_head, prev_upd, prev_state, last_ts = fresh
                    unchanged = bool(
                        pr_head and prev_head == pr_head and prev_upd == pr_updated_at
                    )
                    age = now_sweep_ts - last_ts
                    expected_fresh_state = f"{reconciler.publish_context_for_repo(slug) or 'shadow'}:success"
                    if (
                        unchanged
                        and prev_state == expected_fresh_state
                        and 0.0 <= age < reconciler._settled_pr_refresh_ttl_seconds
                    ):
                        pr_results.append(
                            PrReconcileResult(
                                repo=slug,
                                pr_number=pr_num,
                                head_sha=pr_head,
                                source="poll",
                                profile=reconciler._client.profile.name,
                                status="skipped_fresh",
                            )
                        )
                        continue

                live_budget = reconciler._compute_sweep_pr_budget(slug)
                budget_exhausted = (
                    (sb := sweep_pr_budget_by_scope.get(scope)) is not None
                    and reconciled_by_scope.get(scope, 0) >= sb
                ) or (live_budget is not None and live_budget <= 0)
                if budget_exhausted:
                    pr_results.append(
                        PrReconcileResult(
                            repo=slug,
                            pr_number=pr_num,
                            head_sha=pr_head,
                            source="poll",
                            profile=reconciler._client.profile.name,
                            status="deferred_rate_limit",
                        )
                    )
                    continue

            reconciled_by_scope[scope] = reconciled_by_scope.get(scope, 0) + 1
            task = ReconciliationTask.create(
                repo=slug,
                repo_id=pr_repo_id,
                installation_id=(
                    m
                    if (m := reconciler._client.token_provider.mapped_installation_id(slug))
                    != reconciler._client.token_provider.config.installation_id
                    else None
                ),
                pr_number=pr_num,
                head_sha=pr_head or None,
                source="poll",
                now=reconciler._clock(),
            )
            try:
                receipt = reconciler._dispatcher.dispatch(task)
                if receipt.mode == "inline" and isinstance(receipt.result, list):
                    inline_items = [
                        item
                        for item in receipt.result
                        if isinstance(item, PrReconcileResult)
                    ]
                    if inline_items:
                        pr_res = inline_items[0]
                    else:
                        pr_res = PrReconcileResult(
                            repo=slug,
                            pr_number=pr_num,
                            head_sha=pr_head,
                            source="poll",
                            profile=reconciler._client.profile.name,
                            status="error",
                            error="empty_inline_result",
                        )
                elif receipt.mode == "inline" and isinstance(receipt.result, PrReconcileResult):
                    pr_res = receipt.result
                elif not receipt.accepted:
                    pr_res = PrReconcileResult(
                        repo=slug,
                        pr_number=pr_num,
                        head_sha=pr_head,
                        source="poll",
                        profile=reconciler._client.profile.name,
                        status="error",
                        error="dispatch_rejected",
                    )
                else:
                    with reconciler._checkpoint_lock:
                        reconciler._record_pr_freshness_locked(
                            slug, pr_num, pr_head, pr_updated_at, "dispatched"
                        )
                    pr_res = PrReconcileResult(
                        repo=slug,
                        pr_number=pr_num,
                        head_sha=pr_head,
                        source="poll",
                        profile=reconciler._client.profile.name,
                        status="dispatched",
                    )
            except (
                InstallationRevokedError,
                InstallationPermissionError,
                MutationsHaltedError,
            ) as exc:
                with reconciler._checkpoint_lock:
                    cached_head = reconciler._checkpoint.pr_heads.get(f"{slug}#{pr_num}", pr_head)
                pr_res = PrReconcileResult(
                    repo=slug,
                    pr_number=pr_num,
                    head_sha=cached_head,
                    source="poll",
                    profile=reconciler._client.profile.name,
                    status="halted",
                    owner_action=exc.diagnostic,
                )
            except RepositoryNotAllowedError:
                raise
            except TaskDispatchError:
                with reconciler._checkpoint_lock:
                    cached_head = reconciler._checkpoint.pr_heads.get(f"{slug}#{pr_num}", pr_head)
                pr_res = PrReconcileResult(
                    repo=slug,
                    pr_number=pr_num,
                    head_sha=cached_head,
                    source="poll",
                    profile=reconciler._client.profile.name,
                    status="error",
                    error="dispatch_failed",
                )
            except builder_lineage.ContractError as exc:
                # Quarantine malformed per-PR builder lineage contracts so one bad PR
                # cannot abort the poll sweep or degrade /readyz for healthy repos.
                LOGGER.warning(
                    "Quarantined builder lineage ContractError during poll for %s#%d (%s)",
                    slug,
                    pr_num,
                    type(exc).__name__,
                )
                with reconciler._checkpoint_lock:
                    cached_head = reconciler._checkpoint.pr_heads.get(f"{slug}#{pr_num}", pr_head)
                pr_res = PrReconcileResult(
                    repo=slug,
                    pr_number=pr_num,
                    head_sha=cached_head,
                    source="poll",
                    profile=reconciler._client.profile.name,
                    status="quarantined",
                    error="lineage_contract_error",
                )
            except (GitHubAPIError, GitHubAppAuthError) as exc:
                # Isolate single-PR transient API, rate-limit, or 5xx/network token-exchange
                # errors so remaining PRs and repositories still converge.
                with reconciler._checkpoint_lock:
                    cached_head = reconciler._checkpoint.pr_heads.get(f"{slug}#{pr_num}", pr_head)
                pr_res = PrReconcileResult(
                    repo=slug,
                    pr_number=pr_num,
                    head_sha=cached_head,
                    source="poll",
                    profile=reconciler._client.profile.name,
                    status="error",
                    error=_transient_error_label(exc),
                )
            pr_results.append(pr_res)
            if pr_res.status in {"error", "head_moving", "quarantined"}:
                with reconciler._checkpoint_lock:
                    reconciler._record_pr_freshness_locked(
                        slug,
                        pr_num,
                        pr_res.head_sha or pr_head,
                        pr_updated_at,
                        "quarantined" if pr_res.status == "quarantined" else "error",
                    )
            if pr_res.status == "halted":
                halted_diag = pr_res.owner_action
                break

        with reconciler._checkpoint_lock:
            active_open_count = len(reconciler._checkpoint.open_prs_by_repo.get(slug, ()))
        if halted_diag is not None:
            repo_status = "halted"
        elif not_modified and not any(
            item.status in {"published", "dispatched", "error", "head_moving", "quarantined"}
            for item in pr_results
        ):
            repo_status = "not_modified"
        else:
            repo_status = "reconciled"
        repo_results.append(
            RepoPollResult(
                repo=slug,
                status=repo_status,
                not_modified=not_modified,
                etag=etag,
                open_pr_count=active_open_count,
                pr_results=tuple(pr_results),
                owner_action=halted_diag,
            )
        )
        if halted_diag is not None and reconciler._client.token_provider.is_halted:
            break

    with reconciler._checkpoint_lock:
        reconciler._checkpoint.etags = reconciler._client.export_etags()
        reconciler._checkpoint.save()

    reconciler.emit_worker_heartbeats()

    halted = reconciler._client.token_provider.is_halted
    return PollSweepReport(
        schema="code_mower.githubAppPollSweep.v1",
        profile=reconciler._client.profile.name,
        observed_at=observed_at,
        halted=halted,
        repositories=tuple(repo_results),
        owner_action=reconciler._client.token_provider.owner_action,
    )


__all__ = [
    "DEFAULT_INSTALLATION_HOURLY_LIMIT",
    "DEFAULT_WORKER_HEARTBEAT_INTERVAL_SECONDS",
    "ESTIMATED_REQUESTS_PER_PR",
    "MAX_ADAPTIVE_POLL_INTERVAL_SECONDS",
    "MAX_WORKER_HEARTBEAT_THROTTLE_ENTRIES",
    "POLL_QUOTA_BUDGET_RATIO",
    "POLL_WEBHOOK_RESERVE_RATIO",
    "_active_installation_ids",
    "_public_worker_id",
    "compute_sweep_pr_budget",
    "emit_worker_heartbeats",
    "has_housekeeping_lookup_headroom",
    "poll_once",
    "recommended_poll_interval_seconds",
]
