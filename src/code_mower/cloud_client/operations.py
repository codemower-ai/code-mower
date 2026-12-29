"""High-level CodeMower.com upload operations."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import math
import os
import re
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping

from .. import board
from .. import code_mower_telemetry
from .. import reviewer_spend
from ..file_locks import FileLockError, exclusive_file_lock
from .bundle import MAX_EVENT_COUNT
from .doctor import run_cloud_doctor
from .dogfood import build_dogfood_dry_run_preview, build_dogfood_plan, default_dogfood_reports
from .endpoints import is_local_http_endpoint
from .errors import CloudBundleError
from .events import (
    build_board_snapshot_event,
    build_dogfood_event,
    build_provider_catalog_snapshot_events,
    build_workflow_run_event,
    normalize_event,
    run_gh_pr_list,
    run_gh_run_list,
    validate_cloud_event,
)
from .pr_outcomes import (
    DEFAULT_OBSERVATION_STATE_PATH,
    UNATTRIBUTED_EVIDENCE_LANE,
    build_pr_outcome_event,
    canonical_pr_number,
    load_pr_outcome_observations,
    max_source_freshness,
    pr_outcome_observation_key,
    pr_outcome_observation_record,
    save_pr_outcome_observations,
)
from .export import build_cloud_bundle
from .events import safe_event_type
from .git_metadata import (
    checkout_provenance,
    detect_repo_slug,
    git_top_level,
    materialized_commit_source,
    require_checkout_provenance,
)
from .productivity_windows import load_productivity_window_events
from .tokens import (
    CloudTokenResolution,
    require_cloud_profile_identity,
    require_upload_token,
    resolve_cloud_endpoint,
    resolve_cloud_identity,
    resolve_cloud_token,
)
from .upload import (
    build_upload_payload,
    build_upload_payload_with_identity,
    post_upload_payload,
)


CATCH_UP_TRUST_GUIDANCE = {
    "use_for": "historical activity context and dashboard coverage backfill",
    "do_not_use_for": "reviewer or lens accuracy, lane promotion, or merge-gate policy",
    "next_step": (
        "run current dogfood uploads plus reviewer-runs or calibration evidence "
        "before making provider/lens decisions"
    ),
}

PRODUCTIVITY_BASELINE_TRUST_GUIDANCE = {
    "use_for": "before/after Code Mower correlation context at repo/release scope",
    "do_not_use_for": "causal claims that Code Mower changed productivity",
    "next_step": (
        "compare windows with the same comparison_basis and check "
        "active_time_coverage/defect_coverage before citing a delta"
    ),
}


def _resolve_upload_profile(
    *,
    endpoint: str,
    token_env: str,
    token_file: Path | None,
    token_dir: Path | None,
    install_id: str,
) -> tuple[CloudTokenResolution, str]:
    token_resolution = resolve_cloud_token(
        token_env=token_env,
        token_file=token_file,
        token_dir=token_dir,
        install_id=install_id,
    )
    return token_resolution, resolve_cloud_endpoint(endpoint, token_resolution)


def build_catch_up_summary(
    *,
    repo_slug: str,
    runs: list[dict[str, Any]],
    events: list[dict[str, Any]],
    requested_limit: int,
    include_git_ref: bool,
) -> dict[str, Any]:
    """Summarize imported GitHub Actions history without exposing ref details."""

    def increment(target: dict[str, int], raw: object) -> None:
        value = str(raw or "").strip() or "unknown"
        target[value] = target.get(value, 0) + 1

    workflow_counts: dict[str, int] = {}
    status_counts: dict[str, int] = {}
    conclusion_counts: dict[str, int] = {}
    created_values: list[str] = []
    updated_values: list[str] = []

    for run in runs:
        increment(workflow_counts, run.get("name"))
        increment(status_counts, run.get("status"))
        increment(conclusion_counts, run.get("conclusion"))
        created_at = str(run.get("createdAt") or "").strip()
        updated_at = str(run.get("updatedAt") or "").strip()
        if created_at:
            created_values.append(created_at)
        if updated_at:
            updated_values.append(updated_at)

    return {
        "repo_slug": repo_slug,
        "requested_limit": requested_limit,
        "run_count": len(runs),
        "event_count": len(events),
        "provenance": "imported_history",
        "source_category": "history",
        "history_only": True,
        "calibration_evidence": False,
        "trust_guidance": CATCH_UP_TRUST_GUIDANCE,
        "git_ref_included": include_git_ref,
        "workflow_counts": dict(sorted(workflow_counts.items())),
        "status_counts": dict(sorted(status_counts.items())),
        "conclusion_counts": dict(sorted(conclusion_counts.items())),
        "oldest_run_at": min(created_values) if created_values else "",
        "newest_run_at": max(created_values) if created_values else "",
        "last_updated_at": max(updated_values) if updated_values else "",
    }


def _invalid_spend_ledger_error() -> CloudBundleError:
    """Return the bounded, path-free error for an unusable spend ledger."""

    return CloudBundleError(
        "the reviewer spend ledger could not provide spend evidence; "
        "aborting export/upload rather than reporting coverage without it. "
        "Supply a readable, regular JSON ledger file or omit the ledger path "
        "to use the optional default ledger."
    )


def _reviewer_spend_events(
    *,
    repo_path: Path,
    spend_path: Path | None,
    repo_slug: str,
    team_id: str,
    install_id: str,
    source: str,
    preserve_unattributable: bool = False,
    require_valid_spend: bool = False,
) -> list[dict[str, Any]]:
    explicit_spend = spend_path is not None
    resolved_spend_path = (
        Path(spend_path).expanduser()
        if explicit_spend
        else repo_path / reviewer_spend.DEFAULT_SPEND_PATH
    )
    if explicit_spend and require_valid_spend:
        # An explicitly requested ledger must fail closed: a missing path,
        # directory, symlink, or other non-regular file cannot silently
        # degrade to "no reviewer evidence" and report complete coverage.
        if resolved_spend_path.is_symlink() or not resolved_spend_path.is_file():
            raise _invalid_spend_ledger_error()
    elif require_valid_spend:
        # The optional default ledger may only be silently absent.  Any
        # existing but unusable entry -- directory, dangling symlink,
        # symlink, or other non-regular file -- must fail closed rather
        # than treat a corrupt ledger as no evidence.
        if not resolved_spend_path.exists() and not resolved_spend_path.is_symlink():
            return []
        if resolved_spend_path.is_symlink() or not resolved_spend_path.is_file():
            raise _invalid_spend_ledger_error()
    elif not resolved_spend_path.is_file():
        return []
    try:
        return reviewer_spend.spend_runs_to_events(
            reviewer_spend.load_spend_file(
                resolved_spend_path, required=explicit_spend and require_valid_spend
            ),
            repo_slug=repo_slug,
            team_id=team_id,
            install_id=install_id,
            source=source,
            preserve_unattributable=preserve_unattributable,
        )
    except (OSError, ValueError) as exc:
        if require_valid_spend:
            # ``load_spend_file`` and ``spend_runs_to_events`` diagnostics may
            # embed the raw path; the fail-closed error stays bounded and
            # path-free.
            raise _invalid_spend_ledger_error() from exc
        raise


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _event_match_values(event: Mapping[str, Any]) -> tuple[str, str, str, str]:
    dimensions = _mapping(event.get("dimensions"))
    lane = str(
        dimensions.get("audit_comment_lane_id")
        or dimensions.get("lane_id")
        or dimensions.get("lane")
        or event.get("lens")
        or event.get("provider")
        or ""
    ).strip()
    return (
        str(event.get("repo_slug") or "").strip(),
        canonical_pr_number(dimensions.get("pr_number")),
        lane,
        str(dimensions.get("head_sha") or "").strip(),
    )


def _merge_spend_metrics(
    event: dict[str, Any],
    spend_event: Mapping[str, Any],
) -> dict[str, Any]:
    merged = dict(event)
    metrics = dict(_mapping(event.get("metrics")))
    for key, value in _mapping(spend_event.get("metrics")).items():
        metrics.setdefault(key, value)
    dimensions = dict(_mapping(event.get("dimensions")))
    spend_dimensions = _mapping(spend_event.get("dimensions"))
    if spend_dimensions.get("spend_run_id"):
        dimensions["spend_run_id"] = spend_dimensions["spend_run_id"]
    if spend_event.get("source"):
        dimensions["spend_source"] = spend_event["source"]
    merged["metrics"] = metrics
    merged["dimensions"] = dimensions
    if not _mapping(event.get("tool")) and isinstance(spend_event.get("tool"), Mapping):
        merged["tool"] = dict(spend_event["tool"])
    return merged


def _merge_reviewer_spend_events(
    events: list[dict[str, Any]],
    spend_events: list[dict[str, Any]],
    *,
    include_unmatched_spend: bool = False,
) -> list[dict[str, Any]]:
    if not spend_events:
        return events
    merged = list(events)
    exact_matches: dict[tuple[str, str, str, str], int] = {}
    fallback_matches: dict[tuple[str, str, str], int | None] = {}
    for index, event in enumerate(merged):
        repo_slug, pr_number, lane, head_sha = _event_match_values(event)
        if not repo_slug or not pr_number or not lane:
            continue
        if head_sha:
            exact_matches[(repo_slug, pr_number, lane, head_sha)] = index
        fallback_key = (repo_slug, pr_number, lane)
        fallback_matches[fallback_key] = (
            None if fallback_key in fallback_matches else index
        )

    unmatched: list[dict[str, Any]] = []
    merged_targets: set[int] = set()
    for spend_event in spend_events:
        repo_slug, pr_number, lane, head_sha = _event_match_values(spend_event)
        target_index = None
        if head_sha:
            target_index = exact_matches.get((repo_slug, pr_number, lane, head_sha))
        if target_index is None:
            target_index = fallback_matches.get((repo_slug, pr_number, lane))
        if target_index is None or target_index in merged_targets:
            unmatched.append(spend_event)
            continue
        merged_targets.add(target_index)
        merged[target_index] = _merge_spend_metrics(merged[target_index], spend_event)
    if not include_unmatched_spend:
        return merged
    remaining = max(0, MAX_EVENT_COUNT - len(merged))
    return [*merged, *unmatched[:remaining]]


def board_snapshot_upload(
    *,
    repo_path: Path,
    output_dir: Path,
    repo_slug: str,
    team_id: str,
    install_id: str,
    source: str,
    endpoint: str,
    token_env: str,
    token_file: Path | None = None,
    token_dir: Path | None = None,
    store_path: Path | None = None,
    spend_path: Path | None = None,
    agent_adapters_path: Path | None = None,
    pr_limit: int = 50,
    workflow_limit: int = 20,
    stale_minutes: int = 30,
    event_limit: int = 20,
    require_head_sha: str = "",
    require_clean: bool = False,
    yes: bool,
    timeout: float,
) -> dict[str, Any]:
    repo_path = repo_path.expanduser().resolve()
    provenance_required = bool(require_head_sha.strip() or require_clean)
    if provenance_required:
        # A strict snapshot is attributed to one repository and commit, so the
        # canonical repository root is resolved before anything repository
        # relative is derived. A nested path and the root then produce the same
        # default live metadata inputs rather than two snapshots that differ
        # while claiming the same provenance.
        repo_path = git_top_level(repo_path, required=True)
    detected_repo_slug = repo_slug or detect_repo_slug(repo_path)
    if not detected_repo_slug:
        raise CloudBundleError(
            "unable to detect repo slug; pass --repo-slug OWNER/REPO"
        )
    token_resolution, resolved_endpoint = _resolve_upload_profile(
        endpoint=endpoint,
        token_env=token_env,
        token_file=token_file,
        token_dir=token_dir,
        install_id=install_id,
    )
    resolved_team_id, resolved_install_id = resolve_cloud_identity(
        team_id=team_id,
        install_id=install_id,
        resolution=token_resolution,
    )
    config = board.BoardConfig(
        repo=detected_repo_slug,
        repo_path=str(repo_path),
        store_path=str(store_path) if store_path else None,
        spend_path=str(spend_path) if spend_path else None,
        agent_adapters_path=str(agent_adapters_path) if agent_adapters_path else None,
        pr_limit=pr_limit,
        workflow_limit=workflow_limit,
        stale_minutes=stale_minutes,
        event_limit=event_limit,
    )
    # The checkout must be clean at the required commit before collection, and
    # strict collection then reads a private materialization of that exact
    # commit, so no state other than the required commit can be measured.
    provenance = checkout_provenance(repo_path, required=provenance_required)
    require_checkout_provenance(
        provenance,
        expected_head_sha=require_head_sha,
        require_clean=require_clean,
    )
    if provenance_required:
        # Tracked and source-derived data is read from a private read-only
        # checkout materialized from the required commit, so a tracked file
        # that changes and is restored in the original during collection cannot
        # be observed. The live Code Mower metadata inputs stay bound to the
        # original checkout explicitly rather than following the new repo path.
        metadata_paths = board.resolved_metadata_paths(config)
        with materialized_commit_source(repo_path, provenance["head_sha"]) as stable_path:
            stable_config = replace(
                config,
                repo_path=str(stable_path),
                **metadata_paths,
            )
            snapshot = board.status_payload(stable_config)
            snapshot["timelines"] = board.timelines_payload(stable_config)
    else:
        snapshot = board.status_payload(config)
        snapshot["timelines"] = board.timelines_payload(config)
    collected_provenance = checkout_provenance(repo_path, required=provenance_required)
    if collected_provenance != provenance:
        raise CloudBundleError(
            "source checkout changed while the Board snapshot was collected"
        )
    require_checkout_provenance(
        collected_provenance,
        expected_head_sha=require_head_sha,
        require_clean=require_clean,
    )
    event = build_board_snapshot_event(
        repo_slug=detected_repo_slug,
        team_id=resolved_team_id,
        install_id=resolved_install_id,
        source=source,
        snapshot=snapshot,
        git_provenance=provenance,
    )
    export_result = build_cloud_bundle(
        reports=[],
        events=[event],
        output_dir=output_dir,
        repo_slug=detected_repo_slug,
        team_id=resolved_team_id,
        install_id=resolved_install_id,
        anonymous=False,
    )
    doctor_result = run_cloud_doctor(
        bundle_dir=output_dir,
        endpoint=resolved_endpoint,
        token_env=token_env,
        token_file=token_file,
        token_dir=token_dir,
        install_id=install_id,
        require_token=yes,
    )
    if doctor_result["failures"]:
        return {
            "mode": "cloud-board-snapshot",
            "status": "doctor_failed",
            "repo_slug": detected_repo_slug,
            "event_count": 1,
            "export": export_result,
            "git": provenance,
            "doctor": doctor_result,
        }
    # The manifest identity is derived from the same bytes the payload was
    # built from, so the snapshot names the exact manifest it just wrote.
    payload, manifest_identity = build_upload_payload_with_identity(
        bundle_dir=output_dir,
        include_reports=False,
    )
    if manifest_identity != export_result["manifest_identity"]:
        raise CloudBundleError(
            "the exported Board snapshot manifest was replaced before upload"
        )
    # The install profile is resolved again from disk and the exported bundle's
    # own identity is validated against it, so a profile replaced after this
    # command started cannot preview or post this payload with another token.
    upload_resolution, upload_endpoint = _resolve_upload_profile(
        endpoint=endpoint,
        token_env=token_env,
        token_file=token_file,
        token_dir=token_dir,
        install_id=install_id,
    )
    if upload_endpoint != resolved_endpoint:
        raise CloudBundleError(
            "the resolved cloud endpoint changed while the Board snapshot was "
            "exported; re-select the install profile and retry"
        )
    require_cloud_profile_identity(
        team_id=str(payload.get("team_id") or ""),
        install_id=str(payload.get("install_id") or ""),
        resolution=upload_resolution,
    )
    if not yes:
        return {
            "mode": "cloud-board-snapshot",
            "status": "dry_run",
            "repo_slug": detected_repo_slug,
            "event_count": 1,
            "export": export_result,
            "git": provenance,
            "manifest": manifest_identity,
            "doctor": doctor_result,
            "upload": build_dogfood_dry_run_preview(
                endpoint=resolved_endpoint,
                payload=payload,
            ),
        }
    token = require_upload_token(
        endpoint=resolved_endpoint,
        resolution=upload_resolution,
        local_endpoint=is_local_http_endpoint(resolved_endpoint),
    )
    return {
        "mode": "cloud-board-snapshot",
        "status": "uploaded",
        "repo_slug": detected_repo_slug,
        "event_count": 1,
        "export": export_result,
        "git": provenance,
        "manifest": manifest_identity,
        "doctor": doctor_result,
        "upload": post_upload_payload(
            payload=payload,
            endpoint=resolved_endpoint,
            token=token,
            timeout=timeout,
        ),
    }


DEFAULT_PROVIDER_CATALOG_TTL_SECONDS = 86400
PROVIDER_CATALOG_STATE_SCHEMA = "code_mower.providerCatalogState.v1"
PROVIDER_CATALOG_CI_OPT_IN_ENV = "CODE_MOWER_UPLOAD_PROVIDER_CATALOG_IN_CI"
_PROVIDER_CATALOG_LOCK_TIMEOUT_SECONDS = 2.0
_EPHEMERAL_CI_ENV_KEYS = ("CI", "GITHUB_ACTIONS")
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_LOGGER = logging.getLogger(__name__)


def _is_truthy_env(value: str | None) -> bool:
    return str(value or "").strip().lower() in _TRUTHY_ENV_VALUES


def _is_ephemeral_ci_env(env: Mapping[str, str] | None = None) -> bool:
    eff_env = os.environ if env is None else env
    return any(_is_truthy_env(eff_env.get(key)) for key in _EPHEMERAL_CI_ENV_KEYS)


def _should_suppress_ci_provider_catalog(
    *, allow_ci_provider_catalog: bool = False, force_catalog_snapshot: bool = False, env: Mapping[str, str] | None = None,
) -> bool:
    eff_env = os.environ if env is None else env
    if allow_ci_provider_catalog or force_catalog_snapshot or _is_truthy_env(eff_env.get(PROVIDER_CATALOG_CI_OPT_IN_ENV)):
        return False
    return _is_ephemeral_ci_env(eff_env)


def default_provider_catalog_state_path() -> Path:
    xdg_state_home = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg_state_home or "~/.local/state").expanduser()
    return base / "code-mower" / "provider-catalog-state.json"


def _is_positive_ttl(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and value > 0


def _parse_utc_timestamp(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(dt.UTC) if parsed.tzinfo is not None else None


def _provider_catalog_state_key(
    *, endpoint: str, team_id: str, install_id: str, repo_slug: str, token: str = ""
) -> str:
    team, install = str(team_id or "").strip(), str(install_id or "").strip()
    token_scope = hashlib.sha256(token.encode("utf-8")).hexdigest() if token and not (team and install) else ""
    parts = [str(endpoint or "").strip().rstrip("/"), team, install, str(repo_slug or "").strip().lower(), token_scope]
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode("utf-8")).hexdigest()


_OK_RESPONSE_STATUSES = frozenset({"ok", "accepted", "success", "succeeded", "stored", "uploaded", "ingested"})
_INGEST_AGGREGATE_REFRESH_STATUSES = frozenset({"complete", "not_needed", "stale"})
_INGEST_RECEIPT_KEYS = frozenset({
    "ok", "stored", "uploadId", "createdAt", "reportCount", "reportKinds",
    "acceptedEventCount", "duplicateEventCount", "eventCount", "eventTypes",
    "aggregateRefreshStatus", "reportTextStored",
})
_LEGACY_ACCEPTED_COUNT_KEYS = frozenset({"accepted", "accepted_count", "ingested", "ingested_count", "stored", "stored_count"})
_LEGACY_INSERTED_COUNT_KEYS = frozenset({"inserted", "inserted_count"})
_LEGACY_DUPLICATE_COUNT_KEYS = frozenset({"duplicate", "duplicates", "duplicate_count", "deduplicated"})
_LEGACY_ALLOWED_KEYS = (
    frozenset({"ok", "status"})
    | _LEGACY_ACCEPTED_COUNT_KEYS
    | _LEGACY_INSERTED_COUNT_KEYS
    | _LEGACY_DUPLICATE_COUNT_KEYS
)


def _nonneg_int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _unique_str_list(value: Any) -> list[str] | None:
    if not isinstance(value, list) or not all(isinstance(item, str) and item == item.strip() and bool(item) for item in value):
        return None
    return value if len(set(value)) == len(value) else None


def _single_response_count(response: Mapping[str, Any], keys: frozenset[str]) -> tuple[bool, int | None]:
    vals: list[int] = []
    for k in keys:
        if k in response:
            n = _nonneg_int(response[k])
            if n is None:
                return False, None
            vals.append(n)
    if len(set(vals)) > 1:
        return False, None
    return True, (vals[0] if vals else None)


def _valid_ingest_receipt(
    response: Mapping[str, Any],
    *,
    sent_event_count: int,
    sent_event_type_counts: Mapping[str, int] | None = None,
    sent_report_count: int | None = None,
    sent_report_kinds: frozenset[str] | None = None,
    sent_report_text_included: bool | None = None,
) -> bool:
    if not set(response.keys()).issubset(_INGEST_RECEIPT_KEYS) or response.get("stored") is not True:
        return False
    acc = _nonneg_int(response.get("acceptedEventCount"))
    ins = _nonneg_int(response.get("eventCount"))
    dup = _nonneg_int(response.get("duplicateEventCount"))
    if acc is None or ins is None or dup is None or acc != sent_event_count or (ins + dup) != sent_event_count:
        return False
    if "uploadId" in response and (not isinstance(response["uploadId"], str) or not response["uploadId"].strip()):
        return False
    if "createdAt" in response and _parse_utc_timestamp(response["createdAt"]) is None:
        return False
    rts = response.get("reportTextStored")
    if "reportTextStored" in response and not isinstance(rts, bool):
        return False
    if "aggregateRefreshStatus" in response:
        ars = response["aggregateRefreshStatus"]
        if not isinstance(ars, str) or ars.strip().lower() not in _INGEST_AGGREGATE_REFRESH_STATUSES:
            return False
    rc = _nonneg_int(response["reportCount"]) if "reportCount" in response else None
    if "reportCount" in response and (rc is None or (sent_report_count is not None and rc != sent_report_count)):
        return False
    rk = _unique_str_list(response["reportKinds"]) if "reportKinds" in response else None
    if "reportKinds" in response and (rk is None or (sent_report_kinds is not None and set(rk) != sent_report_kinds)):
        return False
    if rc is not None and rk is not None and ((rc == 0) != (len(rk) == 0) or len(rk) > rc):
        return False
    if rts is True and (
        sent_report_count == 0
        or rc == 0
        or (rk is not None and len(rk) == 0)
        or sent_report_text_included is False
    ):
        return False
    if "eventTypes" in response:
        et = _unique_str_list(response["eventTypes"])
        if et is None or ((ins == 0) != (len(et) == 0)) or len(et) > ins:
            return False
        if sent_event_type_counts is not None:
            et_set = set(et)
            if (
                not et_set.issubset(sent_event_type_counts)
                or sum(sent_event_type_counts[t] for t in et_set) < ins
                or any(c > dup and t not in et_set for t, c in sent_event_type_counts.items())
            ):
                return False
    return True


def _upload_accepted(
    upload_result: Mapping[str, Any],
    *,
    sent_event_count: int,
    sent_event_type_counts: Mapping[str, int] | None = None,
    sent_report_count: int | None = None,
    sent_report_kinds: frozenset[str] | None = None,
    sent_report_text_included: bool | None = None,
) -> bool:
    """Return True only when an ingest response strictly proves all sent events were persisted.

    Accepts only two strict-subset shapes and fails closed on any unknown,
    contradictory, or ambiguous field:
    1. CodeMower `/api/ingest` receipts (`stored=True`,
       `acceptedEventCount == eventCount + duplicateEventCount == sent_event_count`,
       plus internally consistent metadata/eventTypes).
    2. Simple legacy count receipts (`ok=True` plus unambiguous counts matching
       `sent_event_count`, disallowing ambiguous `accepted + duplicate` overlaps).
    """
    status, response = upload_result.get("status"), upload_result.get("response")
    if (
        type(sent_event_count) is not int
        or sent_event_count <= 0
        or type(status) is not int
        or status not in (200, 201)
        or not isinstance(response, dict)
        or response.get("ok") is not True
    ):
        return False
    keys = set(response.keys())
    if "acceptedEventCount" in keys:
        return _valid_ingest_receipt(
            response,
            sent_event_count=sent_event_count,
            sent_event_type_counts=sent_event_type_counts,
            sent_report_count=sent_report_count,
            sent_report_kinds=sent_report_kinds,
            sent_report_text_included=sent_report_text_included,
        )
    if not keys.issubset(_LEGACY_ALLOWED_KEYS):
        return False
    if "status" in response:
        raw_status = response["status"]
        if not isinstance(raw_status, str) or raw_status.strip().lower() not in _OK_RESPONSE_STATUSES:
            return False
    ok_acc, acc = _single_response_count(response, _LEGACY_ACCEPTED_COUNT_KEYS)
    ok_ins, ins = _single_response_count(response, _LEGACY_INSERTED_COUNT_KEYS)
    ok_dup, dup = _single_response_count(response, _LEGACY_DUPLICATE_COUNT_KEYS)
    if not (ok_acc and ok_ins and ok_dup) or (acc is None and ins is None and dup is None):
        return False
    if acc is not None and ins is not None:
        return acc == sent_event_count and (ins + (dup or 0)) == sent_event_count
    if acc is not None:
        return (dup is None or dup == 0) and acc == sent_event_count
    return (ins or 0) + (dup or 0) == sent_event_count


def _provider_catalog_digest(events: list[Mapping[str, Any]]) -> str:
    canonical_items: list[str] = []
    for event in events:
        item = {k: v for k, v in event.items() if k not in {"created_at", "event_id", "source"}}
        if "repo_slug" in item:
            item["repo_slug"] = str(item.get("repo_slug") or "").strip().lower()
        if isinstance(item.get("tool"), Mapping):
            item["tool"] = {k: v for k, v in item["tool"].items() if k != "source"}
        if isinstance(item.get("dimensions"), Mapping):
            item["dimensions"] = {k: v for k, v in item["dimensions"].items() if k not in {"created_at", "probed_at"}}
        canonical_items.append(json.dumps(item, sort_keys=True, separators=(",", ":")))
    canonical_items.sort()
    return hashlib.sha256(json.dumps(canonical_items, separators=(",", ":")).encode("utf-8")).hexdigest()


def _load_provider_catalog_state(path: Path) -> dict[str, dict[str, str]]:
    try:
        resolved = Path(path).expanduser()
        if resolved.is_symlink() or not resolved.is_file():
            return {}
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    raw_entries = payload.get("entries") if isinstance(payload, Mapping) and payload.get("schema") == PROVIDER_CATALOG_STATE_SCHEMA else None
    if not isinstance(raw_entries, Mapping):
        return {}
    entries: dict[str, dict[str, str]] = {}
    for key, item in raw_entries.items():
        if isinstance(key, str) and isinstance(item, Mapping):
            digest, emitted_at = item.get("digest"), item.get("emitted_at")
            if isinstance(digest, str) and digest.strip() and _parse_utc_timestamp(emitted_at) is not None:
                entries[key] = {"digest": digest.strip(), "emitted_at": str(emitted_at).strip()}
    return entries


def _should_throttle_provider_catalog(
    *, state_path: Path, state_key: str, digest: str, ttl_seconds: float, now: dt.datetime
) -> bool:
    if not _is_positive_ttl(ttl_seconds):
        return False
    entry = _load_provider_catalog_state(state_path).get(state_key)
    emitted_at = _parse_utc_timestamp(entry.get("emitted_at")) if entry and entry.get("digest") == digest else None
    return emitted_at is not None and 0.0 <= (now.astimezone(dt.UTC) - emitted_at).total_seconds() < ttl_seconds


def _is_unsafe_state_path(path: Path) -> bool:
    return path.is_symlink() or (path.exists() and not path.is_file())


def _record_provider_catalog_snapshot(
    *, state_path: Path, state_key: str, digest: str, emitted_at: dt.datetime
) -> None:
    """Best-effort atomic update of local catalog snapshot state (fails open)."""

    target = Path(state_path).expanduser()
    lock_path = target.with_name(f"{target.name}.lock")
    try:
        if _is_unsafe_state_path(target) or _is_unsafe_state_path(lock_path):
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        with exclusive_file_lock(lock_path, timeout_seconds=_PROVIDER_CATALOG_LOCK_TIMEOUT_SECONDS):
            if _is_unsafe_state_path(target):
                return
            entries = _load_provider_catalog_state(target)
            entries[state_key] = {"digest": digest, "emitted_at": emitted_at.astimezone(dt.UTC).isoformat()}
            payload = {"schema": PROVIDER_CATALOG_STATE_SCHEMA, "entries": dict(sorted(entries.items()))}
            tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
            try:
                tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                tmp_path.replace(target)
            except OSError:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
    except (OSError, FileLockError):
        return


def dogfood_upload(
    *,
    repo_path: Path,
    output_dir: Path,
    reports: list[tuple[Path, str]],
    events: list[dict[str, Any]],
    spend_path: Path | None,
    repo_slug: str,
    team_id: str,
    install_id: str,
    source: str,
    endpoint: str,
    token_env: str,
    token_file: Path | None = None,
    token_dir: Path | None = None,
    include_reports: bool,
    yes: bool,
    timeout: float,
    catalog_state_path: Path | None = None,
    catalog_snapshot_ttl_seconds: float = DEFAULT_PROVIDER_CATALOG_TTL_SECONDS,
    force_catalog_snapshot: bool = False,
    allow_ci_provider_catalog: bool = False,
) -> dict[str, Any]:
    repo_path = repo_path.expanduser().resolve()
    detected_repo_slug = repo_slug or detect_repo_slug(repo_path)
    if not detected_repo_slug:
        raise CloudBundleError(
            "unable to detect repo slug; pass --repo-slug OWNER/REPO"
        )
    token_resolution, resolved_endpoint = _resolve_upload_profile(
        endpoint=endpoint,
        token_env=token_env,
        token_file=token_file,
        token_dir=token_dir,
        install_id=install_id,
    )
    resolved_team_id, resolved_install_id = resolve_cloud_identity(
        team_id=team_id,
        install_id=install_id,
        resolution=token_resolution,
    )
    resolved_reports = reports or default_dogfood_reports(repo_path)
    spend_events = _reviewer_spend_events(
        repo_path=repo_path,
        spend_path=spend_path,
        repo_slug=detected_repo_slug,
        team_id=resolved_team_id,
        install_id=resolved_install_id,
        source="code-mower cloud dogfood spend",
    )
    dogfood_plan = build_dogfood_plan(
        repo_slug=detected_repo_slug,
        team_id=resolved_team_id,
        install_id=resolved_install_id,
        source=source,
        reports=resolved_reports,
        events=[*events, *spend_events],
    )
    catalog_throttled = False
    catalog_skip_reason: str | None = None
    ci_suppressed = yes and _should_suppress_ci_provider_catalog(
        allow_ci_provider_catalog=allow_ci_provider_catalog, force_catalog_snapshot=force_catalog_snapshot,
    )
    if ci_suppressed:
        provider_catalog_events: list[dict[str, Any]] = []
        catalog_throttled, catalog_skip_reason = True, "ephemeral_ci"
        _LOGGER.info("skipping provider_catalog_snapshot upload in ephemeral CI environment (set %s=1 to opt in)", PROVIDER_CATALOG_CI_OPT_IN_ENV)
    else:
        provider_catalog_events = build_provider_catalog_snapshot_events(
            repo_slug=detected_repo_slug,
            team_id=resolved_team_id,
            install_id=resolved_install_id,
            source=source,
            include_version_probe=True,
        )
        provider_catalog_events = [
            normalize_event(e, "provider_catalog_snapshot") for e in provider_catalog_events
        ]
    effective_catalog_state_path = (
        catalog_state_path if catalog_state_path is not None else default_provider_catalog_state_path()
    )
    catalog_state_key = _provider_catalog_state_key(
        endpoint=resolved_endpoint, team_id=resolved_team_id,
        install_id=resolved_install_id, repo_slug=detected_repo_slug,
        token=token_resolution.token,
    )
    catalog_digest = _provider_catalog_digest(provider_catalog_events) if provider_catalog_events else ""
    if yes and not force_catalog_snapshot and provider_catalog_events and _should_throttle_provider_catalog(
        state_path=effective_catalog_state_path, state_key=catalog_state_key,
        digest=catalog_digest, ttl_seconds=catalog_snapshot_ttl_seconds, now=dt.datetime.now(dt.UTC),
    ):
        provider_catalog_events = []
        catalog_throttled, catalog_skip_reason = True, "ttl_dedup"
    explicit_event_ids = {
        str(e.get("event_id") or "").strip() for e in (*spend_events, *events)
        if isinstance(e, Mapping) and str(e.get("event_id") or "").strip()
    }
    had_explicit_collision = False
    if explicit_event_ids and provider_catalog_events:
        filtered_catalog = [
            e for e in provider_catalog_events if str(e.get("event_id") or "").strip() not in explicit_event_ids
        ]
        had_explicit_collision = len(filtered_catalog) < len(provider_catalog_events)
        provider_catalog_events = filtered_catalog
    all_events = [
        build_dogfood_event(
            repo_path=repo_path,
            plan=dogfood_plan,
        ),
        *provider_catalog_events,
        *spend_events,
        *events,
    ]
    export_result = build_cloud_bundle(
        reports=resolved_reports,
        events=all_events,
        output_dir=output_dir,
        repo_slug=detected_repo_slug,
        team_id=resolved_team_id,
        install_id=resolved_install_id,
        anonymous=False,
    )
    doctor_result = run_cloud_doctor(
        bundle_dir=output_dir,
        endpoint=resolved_endpoint,
        token_env=token_env,
        token_file=token_file,
        token_dir=token_dir,
        install_id=install_id,
        require_token=yes,
    )
    if doctor_result["failures"]:
        return {
            "mode": "cloud-dogfood",
            "status": "doctor_failed",
            "export": export_result,
            "doctor": doctor_result,
            "provider_catalog_snapshot_throttled": catalog_throttled,
            "provider_catalog_snapshot_skip_reason": catalog_skip_reason,
        }
    payload = build_upload_payload(
        bundle_dir=output_dir,
        include_reports=include_reports,
    )
    if not yes:
        return {
            "mode": "cloud-dogfood",
            "status": "dry_run",
            "export": export_result,
            "doctor": doctor_result,
            "provider_catalog_snapshot_throttled": catalog_throttled,
            "provider_catalog_snapshot_skip_reason": catalog_skip_reason,
            "upload": build_dogfood_dry_run_preview(
                endpoint=resolved_endpoint,
                payload=payload,
            ),
        }
    token = require_upload_token(
        endpoint=resolved_endpoint,
        resolution=token_resolution,
        local_endpoint=is_local_http_endpoint(resolved_endpoint),
    )
    upload_result = post_upload_payload(
        payload=payload, endpoint=resolved_endpoint, token=token, timeout=timeout,
    )
    posted_ids = {
        str(e.get("event_id") or "").strip() for e in payload.get("events", [])
        if isinstance(e, Mapping) and e.get("event_type") == "provider_catalog_snapshot"
    }
    expected_ids = {str(e.get("event_id") or "").strip() for e in provider_catalog_events}
    same_identity = (
        str(payload.get("repo_slug") or "").strip().lower() == detected_repo_slug.strip().lower()
        and str(payload.get("team_id") or "").strip() == resolved_team_id.strip()
        and str(payload.get("install_id") or "").strip() == resolved_install_id.strip()
    )
    sent_events = payload.get("events", [])
    sent_event_type_counts: dict[str, int] = {}
    for e in sent_events:
        if isinstance(e, Mapping) and (et := str(e.get("event_type") or "").strip()):
            sent_event_type_counts[et] = sent_event_type_counts.get(et, 0) + 1
    sent_reports = payload.get("reports")
    sent_report_count = len(sent_reports) if isinstance(sent_reports, list) else None
    sent_report_kinds = (
        frozenset(
            str(r.get("kind") or "").strip()
            for r in sent_reports
            if isinstance(r, Mapping) and str(r.get("kind") or "").strip()
        )
        if isinstance(sent_reports, list)
        else None
    )
    sent_report_text_included = (
        any(isinstance(r, Mapping) and bool(r.get("text")) for r in sent_reports)
        if isinstance(sent_reports, list)
        else None
    )
    if (
        provider_catalog_events and expected_ids.issubset(posted_ids) and same_identity
        and not catalog_throttled and not had_explicit_collision
        and _is_positive_ttl(catalog_snapshot_ttl_seconds)
        and _upload_accepted(
            upload_result,
            sent_event_count=len(sent_events),
            sent_event_type_counts=sent_event_type_counts,
            sent_report_count=sent_report_count,
            sent_report_kinds=sent_report_kinds,
            sent_report_text_included=sent_report_text_included,
        )
    ):
        _record_provider_catalog_snapshot(
            state_path=effective_catalog_state_path, state_key=catalog_state_key,
            digest=catalog_digest, emitted_at=dt.datetime.now(dt.UTC),
        )
    return {
        "mode": "cloud-dogfood",
        "status": "uploaded",
        "export": export_result,
        "doctor": doctor_result,
        "provider_catalog_snapshot_throttled": catalog_throttled,
        "provider_catalog_snapshot_skip_reason": catalog_skip_reason,
        "upload": upload_result,
    }


def catch_up_upload(
    *,
    repo_path: Path,
    output_dir: Path,
    repo_slug: str,
    team_id: str,
    install_id: str,
    source: str,
    limit: int,
    endpoint: str,
    token_env: str,
    token_file: Path | None = None,
    token_dir: Path | None = None,
    yes: bool,
    timeout: float,
    include_git_ref: bool,
) -> dict[str, Any]:
    if limit < 1 or limit > MAX_EVENT_COUNT:
        raise CloudBundleError(f"--limit must be between 1 and {MAX_EVENT_COUNT}")
    repo_path = repo_path.expanduser().resolve()
    detected_repo_slug = repo_slug or detect_repo_slug(repo_path)
    if not detected_repo_slug:
        raise CloudBundleError(
            "unable to detect repo slug; pass --repo-slug OWNER/REPO"
        )
    token_resolution, resolved_endpoint = _resolve_upload_profile(
        endpoint=endpoint,
        token_env=token_env,
        token_file=token_file,
        token_dir=token_dir,
        install_id=install_id,
    )
    resolved_team_id, resolved_install_id = resolve_cloud_identity(
        team_id=team_id,
        install_id=install_id,
        resolution=token_resolution,
    )
    runs = run_gh_run_list(
        repo_slug=detected_repo_slug,
        limit=limit,
        repo_path=repo_path,
    )
    events = [
        build_workflow_run_event(
            repo_slug=detected_repo_slug,
            team_id=resolved_team_id,
            install_id=resolved_install_id,
            source=source,
            run=run,
            include_git_ref=include_git_ref,
        )
        for run in runs
    ]
    catch_up_summary = build_catch_up_summary(
        repo_slug=detected_repo_slug,
        runs=runs,
        events=events,
        requested_limit=limit,
        include_git_ref=include_git_ref,
    )
    export_result = build_cloud_bundle(
        reports=[],
        events=events,
        output_dir=output_dir,
        repo_slug=detected_repo_slug,
        team_id=resolved_team_id,
        install_id=resolved_install_id,
        anonymous=False,
    )
    doctor_result = run_cloud_doctor(
        bundle_dir=output_dir,
        endpoint=resolved_endpoint,
        token_env=token_env,
        token_file=token_file,
        token_dir=token_dir,
        install_id=install_id,
        require_token=yes,
    )
    if doctor_result["failures"]:
        return {
            "mode": "cloud-catch-up",
            "status": "doctor_failed",
            "repo_slug": detected_repo_slug,
            "run_count": len(runs),
            "catch_up": catch_up_summary,
            "export": export_result,
            "doctor": doctor_result,
        }
    payload = build_upload_payload(bundle_dir=output_dir, include_reports=False)
    if not yes:
        return {
            "mode": "cloud-catch-up",
            "status": "dry_run",
            "repo_slug": detected_repo_slug,
            "run_count": len(runs),
            "catch_up": catch_up_summary,
            "export": export_result,
            "doctor": doctor_result,
            "upload": build_dogfood_dry_run_preview(
                endpoint=resolved_endpoint,
                payload=payload,
            ),
        }
    token = require_upload_token(
        endpoint=resolved_endpoint,
        resolution=token_resolution,
        local_endpoint=is_local_http_endpoint(resolved_endpoint),
    )
    return {
        "mode": "cloud-catch-up",
        "status": "uploaded",
        "repo_slug": detected_repo_slug,
        "run_count": len(runs),
        "catch_up": catch_up_summary,
        "export": export_result,
        "doctor": doctor_result,
        "upload": post_upload_payload(
            payload=payload,
            endpoint=resolved_endpoint,
            token=token,
            timeout=timeout,
        ),
    }


def reviewer_runs_upload(
    *,
    repo_path: Path,
    verdicts: Path,
    output_dir: Path,
    repo_slug: str,
    team_id: str,
    install_id: str,
    limit: int,
    offset: int = 0,
    endpoint: str,
    token_env: str,
    token_file: Path | None = None,
    token_dir: Path | None = None,
    yes: bool,
    timeout: float,
    include_git_ref: bool,
    spend_path: Path | None = None,
    include_unmatched_spend: bool = False,
) -> dict[str, Any]:
    if limit < 1 or limit > MAX_EVENT_COUNT:
        raise CloudBundleError(f"--limit must be between 1 and {MAX_EVENT_COUNT}")
    if offset < 0:
        raise CloudBundleError("--offset must be non-negative")
    repo_path = repo_path.expanduser().resolve()
    detected_repo_slug = repo_slug or detect_repo_slug(repo_path)
    if not detected_repo_slug:
        raise CloudBundleError(
            "unable to detect repo slug; pass --repo-slug OWNER/REPO"
        )
    token_resolution, resolved_endpoint = _resolve_upload_profile(
        endpoint=endpoint,
        token_env=token_env,
        token_file=token_file,
        token_dir=token_dir,
        install_id=install_id,
    )
    resolved_team_id, resolved_install_id = resolve_cloud_identity(
        team_id=team_id,
        install_id=install_id,
        resolution=token_resolution,
    )
    try:
        events = code_mower_telemetry.export_reviewer_run_events_from_verdicts(
            verdicts,
            repo=detected_repo_slug,
            limit=limit,
            offset=offset,
            include_git_ref=include_git_ref,
        )
    except ValueError as exc:
        raise CloudBundleError(str(exc)) from exc
    spend_events = _reviewer_spend_events(
        repo_path=repo_path,
        spend_path=spend_path,
        repo_slug=detected_repo_slug,
        team_id=resolved_team_id,
        install_id=resolved_install_id,
        source="code-mower cloud reviewer-runs spend",
    )
    events = _merge_reviewer_spend_events(
        events,
        spend_events,
        include_unmatched_spend=include_unmatched_spend,
    )
    if not events:
        return {
            "mode": "cloud-reviewer-runs",
            "status": "no_events",
            "repo_slug": detected_repo_slug,
            "event_count": 0,
            "verdicts": str(verdicts.expanduser()),
            "git_ref_included": include_git_ref,
            "offset": offset,
            "include_unmatched_spend": include_unmatched_spend,
        }
    export_result = build_cloud_bundle(
        reports=[],
        events=events,
        output_dir=output_dir,
        repo_slug=detected_repo_slug,
        team_id=resolved_team_id,
        install_id=resolved_install_id,
        anonymous=False,
    )
    doctor_result = run_cloud_doctor(
        bundle_dir=output_dir,
        endpoint=resolved_endpoint,
        token_env=token_env,
        token_file=token_file,
        token_dir=token_dir,
        install_id=install_id,
        require_token=yes,
    )
    if doctor_result["failures"]:
        return {
            "mode": "cloud-reviewer-runs",
            "status": "doctor_failed",
            "repo_slug": detected_repo_slug,
            "event_count": len(events),
            "offset": offset,
            "include_unmatched_spend": include_unmatched_spend,
            "export": export_result,
            "doctor": doctor_result,
        }
    payload = build_upload_payload(bundle_dir=output_dir, include_reports=False)
    if not yes:
        return {
            "mode": "cloud-reviewer-runs",
            "status": "dry_run",
            "repo_slug": detected_repo_slug,
            "event_count": len(events),
            "offset": offset,
            "include_unmatched_spend": include_unmatched_spend,
            "export": export_result,
            "doctor": doctor_result,
            "upload": build_dogfood_dry_run_preview(
                endpoint=resolved_endpoint,
                payload=payload,
            ),
        }
    token = require_upload_token(
        endpoint=resolved_endpoint,
        resolution=token_resolution,
        local_endpoint=is_local_http_endpoint(resolved_endpoint),
    )
    return {
        "mode": "cloud-reviewer-runs",
        "status": "uploaded",
        "repo_slug": detected_repo_slug,
        "event_count": len(events),
        "offset": offset,
        "include_unmatched_spend": include_unmatched_spend,
        "export": export_result,
        "doctor": doctor_result,
        "upload": post_upload_payload(
            payload=payload,
            endpoint=resolved_endpoint,
            token=token,
            timeout=timeout,
        ),
    }


# Builder evidence filenames embed ``pr-<number>`` when the run is tied to a
# pull request; used only to attribute an unreadable file to a PR.
_BUILDER_EVIDENCE_PR_PATTERN = re.compile(r"(?:^|-)pr-([0-9]+)")


def _builder_evidence_pr_number(filename: str) -> str:
    """Return the canonical PR number encoded in a builder evidence filename, or ""."""

    match = _BUILDER_EVIDENCE_PR_PATTERN.search(filename)
    if not match:
        return ""
    return canonical_pr_number(match.group(1))


def _pr_number_from_run_event(event: Mapping[str, Any]) -> str:
    dimensions = _mapping(event.get("dimensions"))
    number = canonical_pr_number(dimensions.get("pr_number"))
    if number:
        return number
    return canonical_pr_number(event.get("pr_number"))


def _branch_from_builder_run(event: Mapping[str, Any]) -> str:
    dimensions = _mapping(event.get("dimensions"))
    return str(dimensions.get("branch") or event.get("branch") or "").strip()


def _is_positive_int_pr_number(number: str) -> bool:
    """Return True only for a canonical positive integer PR number.

    Kept as a thin wrapper over the shared canonicalizer for any call sites
    that still need a boolean check.
    """

    return bool(canonical_pr_number(number))


def _is_associable_builder_run(payload: Any) -> bool:
    """Return True when a parsed record can be associated directly or by branch.

    Builder records may be written before a PR exists.  A non-empty branch can
    later identify one exact GitHub PR; the upload path performs that bounded
    lookup.  Records without either identity remain fail-closed evidence.
    """

    if not isinstance(payload, dict):
        return False
    if payload.get("event_type") != "builder_run":
        return False
    if not str(payload.get("repo_slug") or "").strip():
        return False
    return _is_positive_int_pr_number(
        _pr_number_from_run_event(payload)
    ) or bool(_branch_from_builder_run(payload))


def _builder_run_events(
    repo_path: Path,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Load local builder_run events; never drop unreadable evidence silently.

    Returns ``(events, unreadable_pr_numbers)``.  ``unreadable_pr_numbers``
    carries one entry per ``*.cloud-event.json`` file that could not be read,
    parsed, or recognized as a ``builder_run`` event: the PR number encoded in
    the filename when the failure can be attributed to a PR, or ``""`` when it
    cannot.  Entries are PR numbers only -- never paths or file contents.
    """

    builder_dir = repo_path / ".code-mower" / "builder-runs"
    try:
        with os.scandir(builder_dir) as it:
            entries = sorted(it, key=lambda entry: entry.name)
    except FileNotFoundError:
        # A genuinely missing inventory is not a failure, but a dangling
        # symlink or otherwise present-but-unreachable path is unusable
        # evidence.  Use an lstat-based check (``is_symlink`` does not follow
        # the final path component) so a dangling symlink still counts as one
        # bounded unattributable failure and prevents complete coverage.
        if builder_dir.is_symlink():
            return [], [""]
        return [], []
    except NotADirectoryError:
        # ``builder-runs`` exists but is not a directory (e.g. a regular file
        # or a symlink to one).  Record a single bounded unattributable
        # failure so this is never treated as empty evidence.
        return [], [""]
    except OSError:
        # The builder-run directory exists but cannot be enumerated.  Record
        # a single bounded unattributable failure so no PR can be reported
        # complete while scanning errors are not recoverable.
        return [], [""]
    events: list[dict[str, Any]] = []
    unreadable: list[str] = []
    for entry in entries:
        if not entry.name.endswith(".cloud-event.json"):
            continue
        try:
            # A non-regular entry whose name matches ``*.cloud-event.json``
            # -- a symlink, directory, fifo, or similar -- is unreadable
            # evidence, not an empty slot: silently skipping it could let a
            # PR report ``complete`` coverage while an attempt is missing.
            if not entry.is_file(follow_symlinks=False):
                unreadable.append(_builder_evidence_pr_number(entry.name))
                continue
            payload = json.loads(Path(entry).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            unreadable.append(_builder_evidence_pr_number(entry.name))
            continue
        if _is_associable_builder_run(payload):
            events.append(payload)
        else:
            unreadable.append(_builder_evidence_pr_number(entry.name))
    return events, unreadable


def pr_outcomes_upload(
    *,
    repo_path: Path,
    output_dir: Path,
    repo_slug: str,
    team_id: str,
    install_id: str,
    source: str,
    limit: int,
    endpoint: str,
    token_env: str,
    token_file: Path | None = None,
    token_dir: Path | None = None,
    yes: bool,
    timeout: float,
    spend_path: Path | None = None,
) -> dict[str, Any]:
    """Build and optionally upload per-PR spend coverage observations."""

    if limit < 1 or limit > MAX_EVENT_COUNT:
        raise CloudBundleError(f"--limit must be between 1 and {MAX_EVENT_COUNT}")
    repo_path = repo_path.expanduser().resolve()
    detected_repo_slug = repo_slug or detect_repo_slug(repo_path)
    if not detected_repo_slug:
        raise CloudBundleError(
            "unable to detect repo slug; pass --repo-slug OWNER/REPO"
        )
    token_resolution, resolved_endpoint = _resolve_upload_profile(
        endpoint=endpoint,
        token_env=token_env,
        token_file=token_file,
        token_dir=token_dir,
        install_id=install_id,
    )
    resolved_team_id, resolved_install_id = resolve_cloud_identity(
        team_id=team_id,
        install_id=install_id,
        resolution=token_resolution,
    )

    pr_records = run_gh_pr_list(
        repo_slug=detected_repo_slug,
        limit=limit,
        repo_path=repo_path,
    )
    pr_numbers_by_branch: dict[str, set[str]] = {}
    for pr in pr_records:
        branch = str(pr.get("headRefName") or "").strip()
        pr_number = canonical_pr_number(pr.get("number"))
        if branch and pr_number:
            pr_numbers_by_branch.setdefault(branch, set()).add(pr_number)

    observation_state_path = repo_path / DEFAULT_OBSERVATION_STATE_PATH
    observation_lock_path = observation_state_path.with_name(
        f"{observation_state_path.name}.lock"
    )
    # ``reverted`` is intentionally absent: GitHub's PR-list ``state`` field
    # cannot prove a rollback, so ``reverted`` is reserved for callers that
    # supply explicit rollback evidence (``reverted_at``).
    state_to_outcome = {
        "open": "open",
        "merged": "merged",
        "closed": "closed_unmerged",
    }

    events: list[dict[str, Any]] = []
    errors: list[str] = []
    lock_acquired = False
    try:
        # Local metadata-only observation state keeps retries idempotent and makes
        # corrected evidence chronologically newer even when no source timestamp
        # (GitHub ``updatedAt`` or run ``created_at``) advanced.  The read,
        # per-PR update, and atomic write are serialized on the repository's
        # exclusive file lock so overlapping ``pr-outcomes`` commands cannot
        # interleave the read-modify-write and lose ordering state.  All local
        # evidence (builder runs and reviewer spend) is loaded, grouped, and
        # fail-closed accounted for inside that same lock so an older local cost
        # snapshot can never be used after a newer correction has already been
        # committed.  The lock is held through bundle creation and payload
        # loading as well: the bundle directory is shared staging, so
        # releasing it early could let a concurrent invocation overwrite the
        # manifest between export and payload assembly and make this command
        # upload the other invocation's observation.  Lock or state-access
        # failures abort before export/upload with a bounded, path-free error.
        with exclusive_file_lock(observation_lock_path):
            lock_acquired = True
            builder_events, unreadable_builder_prs = _builder_run_events(repo_path)
            spend_events = _reviewer_spend_events(
                repo_path=repo_path,
                spend_path=spend_path,
                repo_slug=detected_repo_slug,
                team_id=resolved_team_id,
                install_id=resolved_install_id,
                source=f"{source}-spend",
                # pr-outcomes fails closed: malformed or unattributable reviewer
                # spend rows are preserved as unattributed evidence so they
                # suppress ``complete`` coverage instead of being silently
                # dropped.  An explicitly requested ledger path that is
                # missing, non-regular, unreadable, or malformed aborts the
                # command rather than silently reporting coverage without it;
                # only the absent optional default ledger may mean "no
                # reviewer evidence".
                preserve_unattributable=True,
                require_valid_spend=True,
            )

            run_events: list[dict[str, Any]] = []
            unattributable_evidence_count = 0
            for event in [*builder_events, *spend_events]:
                event_repo = str(event.get("repo_slug") or "").strip()
                # Shared local ledgers may intentionally contain evidence for
                # several repositories.  An explicit different repository is
                # attributable there, not missing evidence for this repo.
                if event_repo and event_repo != detected_repo_slug:
                    continue
                event_pr = _pr_number_from_run_event(event)
                if (
                    not event_pr
                    and event.get("event_type") == "builder_run"
                ):
                    branch = _branch_from_builder_run(event)
                    matches = pr_numbers_by_branch.get(branch, set())
                    if len(matches) == 1:
                        event = dict(event)
                        dimensions = dict(_mapping(event.get("dimensions")))
                        dimensions["pr_number"] = next(iter(matches))
                        event["dimensions"] = dimensions
                        event_pr = _pr_number_from_run_event(event)
                if not _is_positive_int_pr_number(event_pr):
                    unattributable_evidence_count += 1
                    continue
                if not event_repo:
                    unattributable_evidence_count += 1
                    continue
                run_events.append(event)

            events_by_pr: dict[str, list[dict[str, Any]]] = {}
            for event in run_events:
                pr_number = _pr_number_from_run_event(event)
                events_by_pr.setdefault(pr_number, []).append(event)

            # Fail closed on unreadable builder evidence.  A failure attributed
            # to a PR is represented on that PR as an expected attempt with
            # unknown cost (plus a bounded per-PR error), so ``complete``
            # coverage cannot be emitted while other healthy PRs are still
            # processed.  An unattributable failure suppresses ``complete``
            # coverage for every emitted outcome because the missing attempt
            # cannot be proven to belong elsewhere.
            attributed_failures: set[str] = set()
            unattributed_failures = 0
            for failed_pr_number in unreadable_builder_prs:
                if not failed_pr_number:
                    unattributed_failures += 1
                    continue
                if failed_pr_number not in attributed_failures:
                    attributed_failures.add(failed_pr_number)
                    errors.append(
                        f"PR {failed_pr_number}: builder evidence unreadable or "
                        "malformed; attempt counted with unknown cost"
                    )
                events_by_pr.setdefault(failed_pr_number, []).append(
                    {
                        "event_id": "",
                        "event_type": "builder_run",
                        "repo_slug": detected_repo_slug,
                        "dimensions": {
                            "builder_provider": UNATTRIBUTED_EVIDENCE_LANE,
                            "pr_number": failed_pr_number,
                        },
                    }
                )
            if unattributed_failures:
                errors.append(
                    f"{unattributed_failures} builder evidence file(s) unreadable or "
                    "malformed and not attributable to a PR; complete spend coverage "
                    "suppressed"
                )
            if unattributable_evidence_count:
                errors.append(
                    f"{unattributable_evidence_count} parsed attempt(s) could not be "
                    "attributed to a PR; complete spend coverage suppressed"
                )

            observations = load_pr_outcome_observations(observation_state_path)
            candidate_records: list[tuple[dict[str, Any], str, str]] = []
            for pr in pr_records:
                pr_number = canonical_pr_number(pr.get("number"))
                if not pr_number:
                    continue
                state = str(pr.get("state") or "").strip().lower()
                outcome = state_to_outcome.get(state)
                if not outcome:
                    continue
                opened_at = str(pr.get("createdAt") or "").strip()
                if not opened_at:
                    continue
                merged_at = str(pr.get("mergedAt") or "").strip()
                closed_at = str(pr.get("closedAt") or "").strip()
                observation_key = pr_outcome_observation_key(
                    detected_repo_slug, pr_number
                )
                try:
                    event = build_pr_outcome_event(
                        repo_slug=detected_repo_slug,
                        pr_number=pr_number,
                        outcome=outcome,
                        opened_at=opened_at,
                        merged_at=merged_at,
                        closed_at=closed_at,
                        run_events=events_by_pr.get(pr_number, []),
                        team_id=resolved_team_id,
                        install_id=resolved_install_id,
                        source=source,
                        created_at=str(pr.get("updatedAt") or opened_at).strip(),
                        prior_observation=observations.get(observation_key),
                        evidence_incomplete=(
                            unattributed_failures > 0
                            or unattributable_evidence_count > 0
                        ),
                    )
                    validate_cloud_event(event)
                except CloudBundleError as exc:
                    errors.append(f"PR {pr_number}: {exc}")
                    continue
                source_freshness = str(event.pop("source_freshness", ""))
                candidate_records.append((event, observation_key, source_freshness))

            emitted = candidate_records[:MAX_EVENT_COUNT]
            for event, observation_key, source_freshness in emitted:
                events.append(event)
                record = pr_outcome_observation_record(
                    event, source_freshness=source_freshness
                )
                prior_record = observations.get(observation_key)
                if prior_record:
                    # The source-freshness watermark must never regress,
                    # even if an unchanged retry is emitted for an older
                    # snapshot.
                    record["source_freshness"] = max_source_freshness(
                        str(prior_record.get("source_freshness") or ""),
                        record["source_freshness"],
                    )
                observations[observation_key] = record

            if events:
                try:
                    save_pr_outcome_observations(
                        observation_state_path, observations
                    )
                except OSError as exc:
                    # Correction ordering for every emitted outcome depends on
                    # this state: without it, a later correction could tie on
                    # created_at.  Fail closed before export/upload.
                    # ``strerror`` carries the OS reason only -- never a
                    # path -- so diagnostics stay metadata-only.
                    reason = getattr(exc, "strerror", None) or "write failed"
                    raise CloudBundleError(
                        "unable to persist pr_outcome observation state "
                        f"({reason}); aborting export/upload so a later "
                        "correction cannot tie on created_at. Restore write "
                        "access to the repository state directory and retry."
                    ) from exc

            if not events:
                return {
                    "mode": "cloud-pr-outcomes",
                    "status": "no_events",
                    "repo_slug": detected_repo_slug,
                    "event_count": 0,
                    "pr_count": len(pr_records),
                    "errors": errors,
                }

            if len(events) > MAX_EVENT_COUNT:
                events = events[:MAX_EVENT_COUNT]

            export_result = build_cloud_bundle(
                reports=[],
                events=events,
                output_dir=output_dir,
                repo_slug=detected_repo_slug,
                team_id=resolved_team_id,
                install_id=resolved_install_id,
                anonymous=False,
            )
            doctor_result = run_cloud_doctor(
                bundle_dir=output_dir,
                endpoint=resolved_endpoint,
                token_env=token_env,
                token_file=token_file,
                token_dir=token_dir,
                install_id=install_id,
                require_token=yes,
            )
            if doctor_result["failures"]:
                return {
                    "mode": "cloud-pr-outcomes",
                    "status": "doctor_failed",
                    "repo_slug": detected_repo_slug,
                    "event_count": len(events),
                    "pr_count": len(pr_records),
                    "errors": errors,
                    "export": export_result,
                    "doctor": doctor_result,
                }
            # The upload payload is assembled from the on-disk bundle while
            # the observation lock is still held, so a concurrent invocation
            # sharing this output directory cannot swap the manifest out from
            # under it.
            payload = build_upload_payload(
                bundle_dir=output_dir, include_reports=False
            )
    except FileLockError as exc:
        raise CloudBundleError(
            "unable to lock pr_outcome observation state; aborting "
            "export/upload so overlapping pr-outcomes commands cannot lose "
            "ordering state. Retry once the other command finishes."
        ) from exc
    except OSError as exc:
        if lock_acquired:
            # Raised inside the critical section (evidence loading, export,
            # doctor, or payload assembly), not while opening or acquiring
            # the lock file; keep the original failure instead of
            # mislabeling it as a state-access error.
            raise
        # Covers lock-file creation/opening failures (for example a state
        # directory that cannot be created).  ``strerror`` is path-free.
        reason = getattr(exc, "strerror", None) or "I/O failure"
        raise CloudBundleError(
            "unable to access pr_outcome observation state "
            f"({reason}); aborting export/upload. Restore access to the "
            "repository state directory and retry."
        ) from exc

    if not yes:
        return {
            "mode": "cloud-pr-outcomes",
            "status": "dry_run",
            "repo_slug": detected_repo_slug,
            "event_count": len(events),
            "pr_count": len(pr_records),
            "errors": errors,
            "export": export_result,
            "doctor": doctor_result,
            "upload": build_dogfood_dry_run_preview(
                endpoint=resolved_endpoint,
                payload=payload,
            ),
        }
    token = require_upload_token(
        endpoint=resolved_endpoint,
        resolution=token_resolution,
        local_endpoint=is_local_http_endpoint(resolved_endpoint),
    )
    return {
        "mode": "cloud-pr-outcomes",
        "status": "uploaded",
        "repo_slug": detected_repo_slug,
        "event_count": len(events),
        "pr_count": len(pr_records),
        "errors": errors,
        "export": export_result,
        "doctor": doctor_result,
        "upload": post_upload_payload(
            payload=payload,
            endpoint=resolved_endpoint,
            token=token,
            timeout=timeout,
        ),
    }


def parse_repo_sync_spec(spec: str) -> tuple[str, Path]:
    if "=" not in spec:
        return "", Path(spec)
    repo_slug, repo_path = spec.split("=", 1)
    repo_slug = repo_slug.strip()
    repo_path = repo_path.strip()
    if not repo_slug or not repo_path:
        raise CloudBundleError(
            "--repo entries must be PATH or OWNER/REPO=PATH for repo-sync"
        )
    return repo_slug, Path(repo_path)


def repo_sync_output_name(repo_slug: str, repo_path: Path, index: int) -> str:
    raw = repo_slug.replace("/", "__") if repo_slug else repo_path.name
    cleaned = "".join(
        ch.lower() if ch.isalnum() else "-" for ch in raw.strip()
    ).strip("-")
    return f"{cleaned or 'repo'}-{index + 1}"


def _export_window_event_count(step: Mapping[str, Any]) -> int:
    """Return the normalized-window count from a dogfood export step.

    Only events carrying the ``productivity_window_schema`` marker count as
    ``productivity_baseline`` coverage; legacy ``productivity_summary``
    events without the stamp are current-dogfood history, not baselines.
    """

    export = step.get("export")
    if not isinstance(export, Mapping):
        return 0
    try:
        return max(0, int(export.get("productivity_window_event_count") or 0))
    except (TypeError, ValueError):
        return 0


def build_repo_sync_data_class_summary(
    repos: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Summarize synced data by dashboard provenance class."""

    summary: dict[str, dict[str, Any]] = {
        "current_dogfood": {
            "steps": 0,
            "events": 0,
            "description": "current repo metadata and provider inventory",
        },
        "imported_history": {
            "steps": 0,
            "events": 0,
            "description": "sanitized GitHub Actions history",
            "trust_guidance": CATCH_UP_TRUST_GUIDANCE,
        },
        "reviewer_evidence": {
            "steps": 0,
            "events": 0,
            "description": "metadata-only reviewer verdict artifacts",
        },
        "pr_outcome_evidence": {
            "steps": 0,
            "events": 0,
            "description": "per-PR spend coverage observations",
        },
        "productivity_baseline": {
            "steps": 0,
            "events": 0,
            "description": (
                "normalized repository/release productivity windows "
                "(correlation context, not causal proof)"
            ),
            "trust_guidance": PRODUCTIVITY_BASELINE_TRUST_GUIDANCE,
        },
    }
    for repo in repos:
        steps = repo.get("steps")
        if not isinstance(steps, list):
            continue
        for step in steps:
            if not isinstance(step, dict):
                continue
            mode = str(step.get("mode") or "")
            if mode == "cloud-dogfood":
                target = summary["current_dogfood"]
                target["steps"] += 1
                export = step.get("export")
                if isinstance(export, dict):
                    target["events"] += int(export.get("event_count") or 0)
                window_count = _export_window_event_count(step)
                if window_count > 0:
                    baseline = summary["productivity_baseline"]
                    baseline["steps"] += 1
                    baseline["events"] += window_count
            elif mode == "cloud-catch-up":
                target = summary["imported_history"]
                target["steps"] += 1
                catch_up = step.get("catch_up")
                if isinstance(catch_up, dict):
                    target["events"] += int(catch_up.get("event_count") or 0)
                else:
                    target["events"] += int(step.get("run_count") or 0)
            elif mode == "cloud-reviewer-runs":
                target = summary["reviewer_evidence"]
                target["steps"] += 1
                target["events"] += int(step.get("event_count") or 0)
            elif mode == "cloud-pr-outcomes":
                target = summary["pr_outcome_evidence"]
                target["steps"] += 1
                target["events"] += int(step.get("event_count") or 0)
    return summary


def repo_sync_window_events(
    specs: list[str],
    *,
    repo_slug: str,
    team_id: str,
    install_id: str,
    source: str,
) -> list[dict[str, Any]]:
    """Load repo-sync ``EVENT_TYPE=PATH`` entries with per-repo context.

    Window observations (``code_mower.productivityWindow.v1``) convert
    deterministically, filling an empty observation repo slug from the synced
    repo; already-normalized events pass through unchanged. Loading per repo
    keeps repeated syncs idempotent: the same observation file always yields
    the same event id. An observation that carries an explicit repo slug
    disagreeing with the sync target is rejected so one shared ``--event``
    file cannot silently duplicate one repo's window into another repo.
    """

    events: list[dict[str, Any]] = []
    for raw in specs:
        if "=" not in raw:
            raise CloudBundleError(
                "--event entries must use EVENT_TYPE=PATH, for example "
                "productivity_summary=window.json"
            )
        event_type, path_text = raw.split("=", 1)
        loaded = load_productivity_window_events(
            Path(path_text),
            safe_event_type(event_type),
            repo_slug=repo_slug,
            team_id=team_id,
            install_id=install_id,
            source=source,
        )
        if repo_slug:
            for event in loaded:
                observed_slug = str(event.get("repo_slug") or "")
                if observed_slug and observed_slug.lower() != repo_slug.lower():
                    raise CloudBundleError(
                        f"--event window observation repo_slug {observed_slug!r} "
                        f"does not match repo-sync target {repo_slug!r}; "
                        "use a per-repo window file"
                    )
        events.extend(loaded)
    if len(events) > MAX_EVENT_COUNT:
        raise CloudBundleError(f"too many events: {len(events)}; max {MAX_EVENT_COUNT}")
    return events


def repo_sync_upload(
    *,
    repo_specs: list[str],
    output_dir: Path,
    modes: list[str],
    team_id: str,
    install_id: str,
    source_prefix: str,
    limit: int,
    endpoint: str,
    token_env: str,
    token_file: Path | None = None,
    token_dir: Path | None = None,
    include_reports: bool,
    include_git_ref: bool,
    yes: bool,
    timeout: float,
    events: list[str] | None = None,
    catalog_state_path: Path | None = None,
    catalog_snapshot_ttl_seconds: float = DEFAULT_PROVIDER_CATALOG_TTL_SECONDS,
    force_catalog_snapshot: bool = False,
    allow_ci_provider_catalog: bool = False,
) -> dict[str, Any]:
    selected_modes = modes or ["dogfood", "reviewer-runs"]
    event_specs = list(events or [])
    repos: list[dict[str, Any]] = []
    error_count = 0
    step_statuses: list[str] = []
    total_window_events = 0

    for index, spec in enumerate(repo_specs):
        repo_slug, repo_path = parse_repo_sync_spec(spec)
        repo_path = repo_path.expanduser().resolve()
        repo_output_dir = output_dir / repo_sync_output_name(repo_slug, repo_path, index)
        repo_result: dict[str, Any] = {
            "repo_spec": spec,
            "repo_slug": repo_slug,
            "repo_path": str(repo_path),
            "steps": [],
        }

        for mode in selected_modes:
            try:
                if mode == "dogfood":
                    # Resolve the slug before loading window events so the
                    # supported `--repo PATH` form fills slugless observations
                    # exactly as dogfood_upload would below.
                    effective_slug = repo_slug or detect_repo_slug(repo_path)
                    window_events = repo_sync_window_events(
                        event_specs,
                        repo_slug=effective_slug,
                        team_id=team_id,
                        install_id=install_id,
                        source=f"{source_prefix}-dogfood",
                    )
                    total_window_events += len(window_events)
                    if total_window_events > MAX_EVENT_COUNT:
                        raise CloudBundleError(
                            f"too many events: {total_window_events}; "
                            f"max {MAX_EVENT_COUNT}"
                        )
                    step_result = dogfood_upload(
                        repo_path=repo_path,
                        output_dir=repo_output_dir / "dogfood",
                        reports=[],
                        events=window_events,
                        spend_path=None,
                        repo_slug=repo_slug,
                        team_id=team_id,
                        install_id=install_id,
                        source=f"{source_prefix}-dogfood",
                        endpoint=endpoint,
                        token_env=token_env,
                        token_file=token_file,
                        token_dir=token_dir,
                        include_reports=include_reports,
                        yes=yes,
                        timeout=timeout,
                        catalog_state_path=catalog_state_path,
                        catalog_snapshot_ttl_seconds=catalog_snapshot_ttl_seconds,
                        force_catalog_snapshot=force_catalog_snapshot,
                        allow_ci_provider_catalog=allow_ci_provider_catalog,
                    )
                elif mode == "catch-up":
                    step_result = catch_up_upload(
                        repo_path=repo_path,
                        output_dir=repo_output_dir / "catch-up",
                        repo_slug=repo_slug,
                        team_id=team_id,
                        install_id=install_id,
                        source=f"{source_prefix}-catch-up",
                        limit=limit,
                        endpoint=endpoint,
                        token_env=token_env,
                        token_file=token_file,
                        token_dir=token_dir,
                        yes=yes,
                        timeout=timeout,
                        include_git_ref=include_git_ref,
                    )
                elif mode == "reviewer-runs":
                    step_result = reviewer_runs_upload(
                        repo_path=repo_path,
                        verdicts=code_mower_telemetry.default_verdict_artifact_dir(),
                        output_dir=repo_output_dir / "reviewer-runs",
                        repo_slug=repo_slug,
                        team_id=team_id,
                        install_id=install_id,
                        limit=limit,
                        endpoint=endpoint,
                        token_env=token_env,
                        token_file=token_file,
                        token_dir=token_dir,
                        yes=yes,
                        timeout=timeout,
                        include_git_ref=include_git_ref,
                        spend_path=None,
                    )
                elif mode == "pr-outcomes":
                    step_result = pr_outcomes_upload(
                        repo_path=repo_path,
                        output_dir=repo_output_dir / "pr-outcomes",
                        repo_slug=repo_slug,
                        team_id=team_id,
                        install_id=install_id,
                        source=f"{source_prefix}-pr-outcomes",
                        limit=limit,
                        endpoint=endpoint,
                        token_env=token_env,
                        token_file=token_file,
                        token_dir=token_dir,
                        yes=yes,
                        timeout=timeout,
                        spend_path=None,
                    )
                else:  # pragma: no cover - argparse constrains modes.
                    raise CloudBundleError(f"unsupported repo-sync mode: {mode}")
            except CloudBundleError as exc:
                step_result = {
                    "mode": f"cloud-{mode}",
                    "status": "error",
                    "error": str(exc),
                }
            repo_result["repo_slug"] = repo_result["repo_slug"] or str(
                step_result.get("repo_slug") or ""
            )
            repo_result["steps"].append(step_result)
            step_status = str(step_result.get("status") or "")
            step_statuses.append(step_status)
            if step_result.get("status") in {"error", "doctor_failed"}:
                error_count += 1

        repos.append(repo_result)

    status = "dry_run" if not yes else "uploaded"
    if error_count:
        status = "partial"
    elif yes and not any(step_status == "uploaded" for step_status in step_statuses):
        status = "no_events"
    return {
        "mode": "cloud-repo-sync",
        "status": status,
        "repo_count": len(repos),
        "step_count": sum(len(repo["steps"]) for repo in repos),
        "error_count": error_count,
        "modes": selected_modes,
        "data_class_summary": build_repo_sync_data_class_summary(repos),
        "repos": repos,
    }
