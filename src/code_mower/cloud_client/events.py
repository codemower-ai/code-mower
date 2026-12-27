"""Structured cloud event and repository metadata helpers."""

from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any, Mapping

from code_mower import __version__
from code_mower.control_surface_summary import (
    EVENT_TYPE as CONTROL_SURFACE_SUMMARY_EVENT_TYPE,
    validate_control_surface_summary,
)
from code_mower.participants import PARTICIPANTS
from code_mower.provider_registry import REFERENCE_PROVIDERS
from code_mower.providers import (
    build_code_mower_tool_provenance,
    build_provider_lane_tool_provenance,
    normalize_tool_provenance,
)

from .bundle import (
    EXCLUDED_CONTENT,
    MAX_EVENT_COUNT,
    SAFE_EVENT_TYPES,
    SAFE_REPORT_KINDS,
    UNSAFE_METADATA_VALUE_PATTERNS,
    validate_metadata_payload,
)
from .adoption_runs import (
    ADOPTION_RUN_EVENT_TYPE,
    adoption_event_from_result_dict,
    validate_adoption_run_payload,
)
from .dogfood import DogfoodPlan
from .errors import CloudBundleError
from .finding_outcomes import (
    REVIEWER_FINDING_OUTCOME_EVENT_TYPE,
    validate_reviewer_finding_outcome_payload,
)
from .git_metadata import run_git
from .productivity import (
    PRODUCTIVITY_EVENT_TYPE,
    validate_productivity_summary_payload,
)
from .pr_outcomes import PR_OUTCOME_EVENT_TYPE, validate_pr_outcome_payload
from .work_types import validate_work_type_metadata


EVENT_SCHEMA = "code_mower.benchmarkEvent.v1"
_PROVIDER_CATALOG_NAMESPACE = uuid.uuid5(
    uuid.NAMESPACE_URL,
    "https://codemower.com/events/provider-catalog-snapshot/v1",
)
_PROVIDER_CATALOG_VOLATILE_DIMENSION_KEYS = frozenset({"created_at", "probed_at"})
CONTROLLER_EVENT_TYPES = frozenset({
    "controller_decision", "merge_decision", "queue_state_snapshot", "owner_intervention",
})
ORCHESTRATOR_PROVIDERS = frozenset(
    name for name, participant in PARTICIPANTS.items() if participant.orchestrator
)
CUSTOM_ORCHESTRATOR_RE = re.compile(r"custom:[a-z][a-z0-9-]{0,63}")
AUTHORING_RUN_SCHEMA = "code_mower.authoringRun.v1"
CLOUD_EVENT_STRING_FIELDS = (
    "schema",
    "event_type",
    "event_id",
    "created_at",
    "repo_slug",
    "team_id",
    "install_id",
    "source",
    "provider",
    "lens",
    "status",
)
GITHUB_RUN_LIST_FIELDS = (
    "databaseId",
    "name",
    "status",
    "conclusion",
    "event",
    "headBranch",
    "headSha",
    "createdAt",
    "updatedAt",
    "url",
)
GITHUB_PR_LIST_FIELDS = (
    "number",
    "state",
    "createdAt",
    "closedAt",
    "mergedAt",
    "updatedAt",
    "url",
    "headRefName",
)


def safe_kind(value: str) -> str:
    kind = value.strip()
    if kind not in SAFE_REPORT_KINDS:
        allowed = ", ".join(sorted(SAFE_REPORT_KINDS))
        raise CloudBundleError(f"unsupported report kind {value!r}; allowed: {allowed}")
    return kind


def safe_event_type(value: str) -> str:
    event_type = value.strip()
    if event_type not in SAFE_EVENT_TYPES:
        allowed = ", ".join(sorted(SAFE_EVENT_TYPES))
        raise CloudBundleError(
            f"unsupported event type {value!r}; allowed: {allowed}"
        )
    return event_type


def utc_now() -> str:
    return dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()


def build_dogfood_event(
    *,
    repo_path: Path,
    plan: DogfoodPlan,
) -> dict[str, Any]:
    status = run_git(repo_path, ["status", "--porcelain"])
    return {
        "schema": EVENT_SCHEMA,
        "event_id": str(uuid.uuid4()),
        "event_type": "dogfood_upload",
        "created_at": utc_now(),
        "repo_slug": plan.repo_slug,
        "team_id": plan.team_id,
        "install_id": plan.install_id,
        "source": plan.source,
        "provider": "",
        "lens": "",
        "status": "observed",
        "tool": build_code_mower_tool_provenance(
            source=plan.source,
            version=__version__,
            role="reporter",
        ),
        "git": {
            "sha": run_git(repo_path, ["rev-parse", "HEAD"]),
            "branch": run_git(repo_path, ["branch", "--show-current"]),
            "dirty": bool(status),
        },
        "metrics": {
            "report_count": plan.report_count,
            "extra_event_count": plan.extra_event_count,
        },
        "dimensions": {
            "command": "code-mower cloud dogfood",
        },
    }


def event_id_from_github_run(repo_slug: str, run: dict[str, Any]) -> str:
    database_id = str(run.get("databaseId") or "").strip()
    if database_id:
        run_url = f"https://github.com/{repo_slug}/actions/runs/{database_id}"
        return str(uuid.uuid5(uuid.NAMESPACE_URL, run_url))
    run_url = str(run.get("url") or "").strip()
    if run_url:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, run_url))
    return str(uuid.uuid4())


def run_gh_run_list(
    *,
    repo_slug: str,
    limit: int,
    repo_path: Path,
) -> list[dict[str, Any]]:
    command = [
        "gh",
        "run",
        "list",
        "--repo",
        repo_slug,
        "--limit",
        str(limit),
        "--json",
        ",".join(GITHUB_RUN_LIST_FIELDS),
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=repo_path,
            text=True,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise CloudBundleError("GitHub Actions catch-up requires the `gh` CLI") from exc
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise CloudBundleError(
            "unable to read GitHub Actions runs with `gh run list`"
            + (f": {detail}" if detail else "")
        )
    try:
        parsed = json.loads(completed.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise CloudBundleError("`gh run list --json` returned invalid JSON") from exc
    if not isinstance(parsed, list):
        raise CloudBundleError("`gh run list --json` must return a JSON array")
    runs: list[dict[str, Any]] = []
    for item in parsed:
        if not isinstance(item, dict):
            raise CloudBundleError("`gh run list --json` returned a non-object run")
        runs.append(item)
    return runs


def run_gh_pr_list(
    *,
    repo_slug: str,
    limit: int,
    repo_path: Path,
) -> list[dict[str, Any]]:
    """List recent PRs from GitHub to provide outcome truth for pr_outcome events."""

    command = [
        "gh",
        "pr",
        "list",
        "--repo",
        repo_slug,
        "--state",
        "all",
        "--limit",
        str(limit),
        "--json",
        ",".join(GITHUB_PR_LIST_FIELDS),
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=repo_path,
            text=True,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise CloudBundleError("GitHub PR outcome sync requires the `gh` CLI") from exc
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise CloudBundleError(
            "unable to read GitHub PR list with `gh pr list`"
            + (f": {detail}" if detail else "")
        )
    try:
        parsed = json.loads(completed.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise CloudBundleError("`gh pr list --json` returned invalid JSON") from exc
    if not isinstance(parsed, list):
        raise CloudBundleError("`gh pr list --json` must return a JSON array")
    prs: list[dict[str, Any]] = []
    for item in parsed:
        if not isinstance(item, dict):
            raise CloudBundleError("`gh pr list --json` returned a non-object PR")
        prs.append(item)
    return prs


def build_workflow_run_event(
    *,
    repo_slug: str,
    team_id: str,
    install_id: str,
    source: str,
    run: dict[str, Any],
    include_git_ref: bool,
) -> dict[str, Any]:
    status = str(run.get("conclusion") or run.get("status") or "observed")
    dimensions: dict[str, Any] = {
        "workflow_name": str(run.get("name") or ""),
        "trigger": str(run.get("event") or ""),
        "run_status": str(run.get("status") or ""),
        "run_conclusion": str(run.get("conclusion") or ""),
        "run_url": str(run.get("url") or ""),
        "updated_at": str(run.get("updatedAt") or ""),
    }
    if include_git_ref:
        dimensions["head_branch"] = str(run.get("headBranch") or "")
        dimensions["head_sha"] = str(run.get("headSha") or "")
    event = {
        "schema": EVENT_SCHEMA,
        "event_id": event_id_from_github_run(repo_slug, run),
        "event_type": "workflow_run",
        "created_at": str(run.get("createdAt") or utc_now()),
        "repo_slug": repo_slug,
        "team_id": team_id,
        "install_id": install_id,
        "source": source,
        "provider": "",
        "lens": "base",
        "status": status,
        "tool": normalize_tool_provenance(
            {
                "role": "workflow",
                "tool_name": "github-actions",
                "provider": "github",
                "integration": "github-actions",
                "lens": "base",
                "source": source,
            }
        ),
        "metrics": {},
        "dimensions": dimensions,
    }
    return normalize_event(event, "workflow_run")


def provider_catalog_snapshot_event_id(
    *,
    repo_slug: str,
    team_id: str,
    install_id: str,
    lane_id: str,
    tool: Mapping[str, Any],
    dimensions: Mapping[str, Any],
    metrics: Mapping[str, Any],
) -> str:
    """Return a content-addressed UUIDv5 for idempotent catalog snapshot dedup."""

    canonical_tool = {k: v for k, v in tool.items() if k != "source"}
    canonical_dimensions = {
        k: v for k, v in dimensions.items()
        if k not in _PROVIDER_CATALOG_VOLATILE_DIMENSION_KEYS
    }
    canonical_key = json.dumps(
        {
            "repo_slug": str(repo_slug or "").strip().lower(),
            "team_id": str(team_id or "").strip(),
            "install_id": str(install_id or "").strip(),
            "lane_id": str(lane_id or "").strip(),
            "tool": canonical_tool,
            "dimensions": canonical_dimensions,
            "metrics": metrics,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return str(uuid.uuid5(_PROVIDER_CATALOG_NAMESPACE, canonical_key))


def build_provider_catalog_snapshot_events(
    *,
    repo_slug: str,
    team_id: str,
    install_id: str,
    source: str,
    include_version_probe: bool = True,
) -> list[dict[str, Any]]:
    """Build metadata-only events describing configured provider lanes.

    Catalog snapshots are coverage evidence, not reviewer-quality evidence.
    They let CodeMower.com report which configured AI tools have exact
    tool/model/version metadata and which still need adapter work.
    """

    events: list[dict[str, Any]] = []
    for lane_id, lane in sorted(REFERENCE_PROVIDERS.items()):
        tool, detail = build_provider_lane_tool_provenance(
            lane_id,
            lane,
            source=source,
            include_version_probe=include_version_probe,
        )
        event = {
            "schema": EVENT_SCHEMA,
            "event_id": "",
            "event_type": "provider_catalog_snapshot",
            "created_at": utc_now(),
            "repo_slug": repo_slug,
            "team_id": team_id,
            "install_id": install_id,
            "source": source,
            "provider": tool.get("provider", ""),
            "lens": tool.get("lens", ""),
            "status": "observed",
            "tool": tool,
            "metrics": {},
            "dimensions": {
                "lane_id": lane_id,
                "lane_type": lane.lane_type,
                "driver": lane.driver,
                "informational": lane.informational,
                "merge_authority": lane.merge_authority,
                "enabled_by_default": lane.enabled_by_default,
                "trigger_policy": lane.trigger_policy,
                "spend_policy": lane.spend_policy,
                "model_known": bool(tool.get("model")),
                "version_known": bool(tool.get("tool_version")),
                "catalog_snapshot": True,
                **detail,
            },
        }
        event["event_id"] = provider_catalog_snapshot_event_id(
            repo_slug=repo_slug,
            team_id=team_id,
            install_id=install_id,
            lane_id=lane_id,
            tool=tool,
            dimensions=event["dimensions"],
            metrics=event["metrics"],
        )
        events.append(normalize_event(event, "provider_catalog_snapshot"))
    return events


def validate_orchestrator_provider(value: Any) -> str:
    """Validate categorical host identity without echoing untrusted input."""
    if not isinstance(value, str) or (
        value not in ORCHESTRATOR_PROVIDERS
        and CUSTOM_ORCHESTRATOR_RE.fullmatch(value) is None
    ):
        raise CloudBundleError(
            "orchestrator_provider must be a known orchestrator provider "
            f"({', '.join(sorted(ORCHESTRATOR_PROVIDERS))}) or custom:<slug>; "
            "slug must be 1-64 lowercase letters, digits, or hyphens, starting with a letter"
        )
    validate_metadata_payload({"orchestrator_provider": value})
    return value


def validate_cloud_event(value: Any) -> dict[str, Any]:
    """Validate Code Mower's metadata-only cloud event boundary.

    The validator is intentionally additive-friendly: unknown fields are allowed,
    but required normalized fields, nested objects, and privacy-safe metadata are
    enforced before events are written into upload bundles.
    """

    if not isinstance(value, dict):
        raise CloudBundleError("structured cloud event must be a JSON object")
    validate_metadata_payload(value)
    if value.get("schema") != EVENT_SCHEMA:
        raise CloudBundleError(
            f"unsupported event schema {value.get('schema')!r}; expected {EVENT_SCHEMA}"
        )
    safe_event_type(str(value.get("event_type") or ""))
    for key in CLOUD_EVENT_STRING_FIELDS:
        if not isinstance(value.get(key), str):
            raise CloudBundleError(f"structured event field {key} must be a string")
    for key in ("metrics", "dimensions", "tool"):
        if not isinstance(value.get(key), dict):
            raise CloudBundleError(f"structured event field {key} must be an object")
    if (
        value["event_type"] in CONTROLLER_EVENT_TYPES
        and "orchestrator_provider" in value["dimensions"]
    ):
        validate_orchestrator_provider(value["dimensions"]["orchestrator_provider"])
    if value["event_type"] == PRODUCTIVITY_EVENT_TYPE:
        validate_productivity_summary_payload(value)
    if value["event_type"] == PR_OUTCOME_EVENT_TYPE:
        validate_pr_outcome_payload(value)
    if value["event_type"] == ADOPTION_RUN_EVENT_TYPE:
        validate_adoption_run_payload(value)
    if value["event_type"] == REVIEWER_FINDING_OUTCOME_EVENT_TYPE:
        validate_reviewer_finding_outcome_payload(value)
    if value["event_type"] == CONTROL_SURFACE_SUMMARY_EVENT_TYPE:
        validate_control_surface_summary(value)
    validate_work_type_metadata(value["dimensions"], value["event_type"], value["tool"])
    return value


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _optional_number(value: Any) -> float | int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return value
    return None


def _int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return int(value)
    return None


def _safe_dimension_text(value: object, *, max_length: int = 160) -> str:
    text = " ".join(str(value or "").strip().split())
    if not text:
        return ""
    if any(pattern.search(text) for pattern in UNSAFE_METADATA_VALUE_PATTERNS):
        return "[redacted]"
    return text[:max_length]


def _safe_url(value: object) -> str:
    text = _safe_dimension_text(value, max_length=300)
    return text if text.startswith(("https://", "http://")) else ""


def _safe_labels(value: object) -> dict[str, list[str]]:
    labels = value if isinstance(value, Mapping) else {}
    safe: dict[str, list[str]] = {}
    for key in ("builder", "dispatched", "needs", "done", "blocked"):
        raw_items = labels.get(key)
        if not isinstance(raw_items, list):
            continue
        items = [_safe_dimension_text(item, max_length=80) for item in raw_items]
        safe[key] = [item for item in items if item]
    return safe


def _safe_checks(value: object) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    checks = []
    for item in value[:8]:
        check = item if isinstance(item, Mapping) else {}
        name = _safe_dimension_text(check.get("name"), max_length=120)
        state = _safe_dimension_text(check.get("state"), max_length=40)
        if name or state:
            checks.append({"name": name or "check", "state": state or "unknown"})
    return checks


def _is_present_metadata(value: object) -> bool:
    return value not in ("", None) and value != [] and value != {}


def _safe_pr_summary(value: object) -> dict[str, Any]:
    pr = value if isinstance(value, Mapping) else {}
    summary: dict[str, Any] = {
        "number": _int(pr.get("number")) or 0,
        "url": _safe_url(pr.get("url")),
        "branch": _safe_dimension_text(pr.get("branch"), max_length=120),
        "author": _safe_dimension_text(pr.get("author"), max_length=80),
        "is_draft": bool(pr.get("is_draft")),
        "merge_state": _safe_dimension_text(pr.get("merge_state"), max_length=40),
        "updated_at": _safe_dimension_text(pr.get("updated_at"), max_length=80),
        "head_sha_prefix": _safe_dimension_text(pr.get("head_sha"), max_length=80)[:12],
        "labels": _safe_labels(pr.get("labels")),
        "checks": _safe_checks(pr.get("checks")),
        "stale": bool(pr.get("stale")),
        "next_action": _safe_dimension_text(pr.get("next_action"), max_length=120),
    }
    return {key: item for key, item in summary.items() if _is_present_metadata(item)}


def _safe_owner_item(value: object) -> dict[str, Any]:
    item = value if isinstance(value, Mapping) else {}
    summary: dict[str, Any] = {
        "kind": _safe_dimension_text(item.get("kind"), max_length=60),
        "priority": _int(item.get("priority")) or 0,
        "pr_number": _int(item.get("pr_number")) or 0,
        "url": _safe_url(item.get("url")),
        "branch": _safe_dimension_text(item.get("branch"), max_length=120),
        "author": _safe_dimension_text(item.get("author"), max_length=80),
        "updated_at": _safe_dimension_text(item.get("updated_at"), max_length=80),
        "head_sha_prefix": _safe_dimension_text(item.get("head_sha_prefix"), max_length=80)[:12],
        "next_action": _safe_dimension_text(item.get("next_action"), max_length=120),
    }
    if labels := item.get("labels"):
        summary["labels"] = [
            label
            for label in (_safe_dimension_text(label, max_length=80) for label in labels if isinstance(label, str))
            if label
        ][:8]
    if checks := item.get("checks"):
        summary["checks"] = [
            check
            for check in (_safe_dimension_text(check, max_length=120) for check in checks if isinstance(check, str))
            if check
        ][:8]
    return {key: data for key, data in summary.items() if _is_present_metadata(data)}


def _safe_agent_card(value: object) -> dict[str, Any]:
    card = value if isinstance(value, Mapping) else {}
    summary: dict[str, Any] = {
        "provider": _safe_dimension_text(card.get("provider"), max_length=40),
        "role": _safe_dimension_text(card.get("role"), max_length=40),
        "status": _safe_dimension_text(card.get("status"), max_length=40),
        "lane": _safe_dimension_text(card.get("lane"), max_length=80),
        "label": _safe_dimension_text(card.get("label"), max_length=80),
        "repo": _safe_dimension_text(card.get("repo"), max_length=120),
        "branch": _safe_dimension_text(card.get("branch"), max_length=120),
        "pr_number": _int(card.get("pr_number")),
        "issue_number": _int(card.get("issue_number")),
        "head_sha_prefix": _safe_dimension_text(card.get("head_sha_prefix"), max_length=80)[:12],
        "url": _safe_url(card.get("url")),
        "started_at": _safe_dimension_text(card.get("started_at"), max_length=80),
        "updated_at": _safe_dimension_text(card.get("updated_at"), max_length=80),
        "next_action": _safe_dimension_text(card.get("next_action"), max_length=120),
    }
    return {key: item for key, item in summary.items() if _is_present_metadata(item)}


def _safe_workflow_run(value: object) -> dict[str, Any]:
    run = value if isinstance(value, Mapping) else {}
    summary: dict[str, Any] = {
        "id": _int(run.get("id")),
        "workflow": _safe_dimension_text(run.get("workflow"), max_length=120),
        "status": _safe_dimension_text(run.get("status"), max_length=40),
        "conclusion": _safe_dimension_text(run.get("conclusion"), max_length=40),
        "event": _safe_dimension_text(run.get("event"), max_length=80),
        "branch": _safe_dimension_text(run.get("branch"), max_length=120),
        "updated_at": _safe_dimension_text(run.get("updated_at"), max_length=80),
        "url": _safe_url(run.get("url")),
    }
    return {key: item for key, item in summary.items() if _is_present_metadata(item)}


def _safe_spend_groups(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    groups = []
    for item in value[:20]:
        group = item if isinstance(item, Mapping) else {}
        groups.append(
            {
                "lane": _safe_dimension_text(group.get("lane"), max_length=80),
                "verdict": _safe_dimension_text(group.get("verdict"), max_length=40),
                "runs": _int(group.get("runs")) or 0,
                "wall_seconds_total": _optional_number(group.get("wall_seconds_total")),
                "wall_seconds_avg": _optional_number(group.get("wall_seconds_avg")),
                "cost_usd_total": _optional_number(group.get("cost_usd_total")),
                "total_tokens": _int(group.get("total_tokens")) or 0,
            }
        )
    return groups


def _safe_supervised_issue(value: object) -> dict[str, Any]:
    issue = value if isinstance(value, Mapping) else {}
    labels = issue.get("labels") if isinstance(issue.get("labels"), list) else []
    summary: dict[str, Any] = {
        "number": _int(issue.get("number")) or 0,
        "url": _safe_url(issue.get("url")),
        "author": _safe_dimension_text(issue.get("author"), max_length=80),
        "updated_at": _safe_dimension_text(issue.get("updated_at"), max_length=80),
        "builder_lane": _safe_dimension_text(issue.get("builder_lane"), max_length=80),
        "assigned": bool(issue.get("assigned")),
        "dispatched": bool(issue.get("dispatched")),
        "owner_action": bool(issue.get("owner_action")),
        "labels": [
            label
            for label in (_safe_dimension_text(label, max_length=80) for label in labels if isinstance(label, str))
            if label
        ][:12],
    }
    return {key: item for key, item in summary.items() if _is_present_metadata(item)}


def _safe_reviewer_outcomes(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    outcomes = []
    for item in value[:20]:
        outcome = item if isinstance(item, Mapping) else {}
        summary: dict[str, Any] = {
            "lane_id": _safe_dimension_text(outcome.get("lane_id"), max_length=80),
            "config_lane_id": _safe_dimension_text(outcome.get("config_lane_id"), max_length=80),
            "verdict": _safe_dimension_text(outcome.get("verdict"), max_length=40),
            "promoted": bool(outcome.get("promoted")),
        }
        outcomes.append(
            {key: data for key, data in summary.items() if _is_present_metadata(data)}
        )
    return outcomes


def _safe_supervised_decision(value: object) -> dict[str, Any]:
    decision = value if isinstance(value, Mapping) else {}
    summary: dict[str, Any] = {
        "decision_state": _safe_dimension_text(decision.get("decision_state"), max_length=80),
        "stop_condition": _safe_dimension_text(decision.get("stop_condition"), max_length=80),
        "next_action": _safe_dimension_text(decision.get("next_action"), max_length=120),
        "next_detail": _safe_dimension_text(decision.get("next_detail"), max_length=200),
        "lane_id": _safe_dimension_text(decision.get("lane_id"), max_length=80),
        "pr_number": _int(decision.get("pr_number")) or 0,
        "issue_number": _int(decision.get("issue_number")) or 0,
        "owner_action_kind": _safe_dimension_text(decision.get("owner_action_kind"), max_length=80),
        "gate_status": _safe_dimension_text(decision.get("gate_status"), max_length=40),
        "author_lane_excluded": bool(decision.get("author_lane_excluded")),
        "promoted_reviewers_passed": bool(decision.get("promoted_reviewers_passed")),
        "would_mutate": bool(decision.get("would_mutate")),
        "reviewer_outcomes": _safe_reviewer_outcomes(decision.get("reviewer_outcomes")),
    }
    return {key: item for key, item in summary.items() if _is_present_metadata(item)}


def _safe_supervised_pilot(value: object) -> dict[str, Any]:
    supervised = value if isinstance(value, Mapping) else {}
    queue = _as_mapping(supervised.get("queue"))
    metrics = _as_mapping(queue.get("metrics"))
    active_lanes = _as_mapping(queue.get("active_lanes"))
    active_prs = supervised.get("active_prs") if isinstance(supervised.get("active_prs"), list) else []
    active_issues = (
        supervised.get("active_issues")
        if isinstance(supervised.get("active_issues"), list)
        else []
    )
    summary: dict[str, Any] = {
        "schema": _safe_dimension_text(supervised.get("schema"), max_length=80),
        "enabled": bool(supervised.get("enabled")),
        "controller_mode": _safe_dimension_text(supervised.get("controller_mode"), max_length=40),
        "cycle_state": _safe_dimension_text(supervised.get("cycle_state"), max_length=80),
        "generated_at": _safe_dimension_text(supervised.get("generated_at"), max_length=80),
        "decision": _safe_supervised_decision(supervised.get("decision")),
        "queue": {
            "metrics": {
                "active_lane_count": _int(metrics.get("active_lane_count")) or 0,
                "blocked_pr_count": _int(metrics.get("blocked_pr_count")) or 0,
                "open_pr_count": _int(metrics.get("open_pr_count")) or 0,
                "owner_action_count": _int(metrics.get("owner_action_count")) or 0,
                "ready_issue_count": _int(metrics.get("ready_issue_count")) or 0,
                "ready_pr_count": _int(metrics.get("ready_pr_count")) or 0,
                "stale_evidence_count": _int(metrics.get("stale_evidence_count")) or 0,
            },
            "active_lanes": {
                _safe_dimension_text(key, max_length=80): _int(count) or 0
                for key, count in active_lanes.items()
                if _safe_dimension_text(key, max_length=80)
            },
        },
        "active_prs": [_safe_pr_summary(pr) for pr in active_prs[:50]],
        "active_issues": [_safe_supervised_issue(issue) for issue in active_issues[:50]],
    }
    return {key: item for key, item in summary.items() if _is_present_metadata(item)}


def build_board_snapshot_event(
    *,
    repo_slug: str,
    team_id: str,
    install_id: str,
    source: str,
    snapshot: Mapping[str, Any],
    git_provenance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    remote = _as_mapping(snapshot.get("remote"))
    board_meta = _as_mapping(snapshot.get("board"))
    owner_queue = _as_mapping(snapshot.get("owner_queue"))
    agent_adapters = _as_mapping(snapshot.get("agent_adapters"))
    timelines = _as_mapping(snapshot.get("timelines"))
    supervised_pilot = _as_mapping(snapshot.get("supervised_pilot"))
    gate_health = _as_mapping(remote.get("gate_health"))
    prs = remote.get("pull_requests") if isinstance(remote.get("pull_requests"), list) else []
    runs = remote.get("workflow_runs") if isinstance(remote.get("workflow_runs"), list) else []
    owner_entries = owner_queue.get("entries") if isinstance(owner_queue.get("entries"), list) else []
    agent_cards = agent_adapters.get("agents") if isinstance(agent_adapters.get("agents"), list) else []
    verdict_entries = _as_mapping(timelines.get("verdicts")).get("entries")
    spend = _as_mapping(timelines.get("spend"))
    spend_groups = spend.get("groups") if isinstance(spend.get("groups"), list) else []
    verdict_count = len(verdict_entries) if isinstance(verdict_entries, list) else 0
    event = {
        "schema": EVENT_SCHEMA,
        "event_id": str(uuid.uuid4()),
        "event_type": "board_snapshot",
        "created_at": _safe_dimension_text(snapshot.get("generated_at"), max_length=80) or utc_now(),
        "repo_slug": repo_slug,
        "team_id": team_id,
        "install_id": install_id,
        "source": source,
        "provider": "code-mower",
        "lens": "board",
        "status": "observed",
        "tool": build_code_mower_tool_provenance(
            source=source,
            version=__version__,
            role="reporter",
        ),
        "metrics": {
            "open_pr_count": len(prs),
            "workflow_run_count": len(runs),
            "gate_alert_count": len(gate_health.get("alerts") or []),
            "owner_queue_count": len(owner_entries),
            "agent_card_count": len(agent_cards),
            "verdict_count": verdict_count,
            "spend_group_count": len(spend_groups),
            "supervised_open_pr_count": _int(
                _as_mapping(_as_mapping(supervised_pilot.get("queue")).get("metrics")).get("open_pr_count")
            )
            or 0,
            "supervised_ready_issue_count": _int(
                _as_mapping(_as_mapping(supervised_pilot.get("queue")).get("metrics")).get("ready_issue_count")
            )
            or 0,
            "supervised_owner_action_count": _int(
                _as_mapping(_as_mapping(supervised_pilot.get("queue")).get("metrics")).get("owner_action_count")
            )
            or 0,
        },
        "dimensions": {
            "snapshot_schema": "code_mower.cloudBoardSnapshot.v1",
            "lane_status_schema": _safe_dimension_text(snapshot.get("schema"), max_length=80),
            "board_schema": _safe_dimension_text(board_meta.get("schema"), max_length=80),
            "generated_at": _safe_dimension_text(snapshot.get("generated_at"), max_length=80),
            "next_action": _safe_dimension_text(snapshot.get("next_action"), max_length=120),
            "remote_available": bool(remote.get("available")),
            "gate_status": _safe_dimension_text(gate_health.get("status"), max_length=40),
            "pull_requests": [_safe_pr_summary(pr) for pr in prs[:50]],
            "workflow_runs": [_safe_workflow_run(run) for run in runs[:20]],
            "owner_queue": [_safe_owner_item(item) for item in owner_entries[:50]],
            "agent_cards": [_safe_agent_card(card) for card in agent_cards[:50]],
            "supervised_pilot": _safe_supervised_pilot(supervised_pilot),
            "timelines": {
                "verdict_count": verdict_count,
                "spend_available": bool(spend.get("available")),
                "spend_groups": _safe_spend_groups(spend_groups),
            },
            "privacy_excluded_content": list(EXCLUDED_CONTENT),
        },
    }
    provenance = _as_mapping(git_provenance)
    if provenance:
        # The commit and cleanliness of the checkout the snapshot was read
        # from, so the evidence itself names the source it describes.
        event["dimensions"]["source_git"] = {
            "available": bool(provenance.get("available")),
            "head_sha": _safe_dimension_text(provenance.get("head_sha"), max_length=40),
            "clean": bool(provenance.get("clean")),
            "dirty_entry_count": _int(provenance.get("dirty_entry_count")) or 0,
        }
    return validate_cloud_event(event)


def _authoring_run_event_id(value: Mapping[str, Any]) -> str:
    parts = [
        "authoring-run",
        _text(value.get("repo")),
        _text(value.get("experiment_id")),
        _text(value.get("run_id")),
        _text(value.get("branch")),
        _text(value.get("pull_request")),
    ]
    return str(uuid.uuid5(uuid.NAMESPACE_URL, ":".join(parts)))


def _builder_event_from_authoring_run(
    value: Mapping[str, Any],
    event_type: str,
) -> dict[str, Any] | None:
    if event_type != "builder_run" or value.get("schema") != AUTHORING_RUN_SCHEMA:
        return None

    builder = _as_mapping(value.get("builder"))
    executor = _as_mapping(value.get("executor"))
    command = _as_mapping(executor.get("command"))
    provider = _text(builder.get("provider"))
    tool_name = _text(builder.get("tool")) or provider
    elapsed_seconds = _optional_number(value.get("elapsed_seconds"))
    status = _text(value.get("status")) or "observed"
    event = {
        "schema": EVENT_SCHEMA,
        "event_id": _authoring_run_event_id(value),
        "event_type": "builder_run",
        "created_at": _text(value.get("started_at")) or utc_now(),
        "repo_slug": _text(value.get("repo")),
        "team_id": "",
        "install_id": "",
        "source": "code-mower-builder-experiment",
        "provider": provider,
        "lens": "implementation",
        "status": status,
        "tool": {
            "role": "builder",
            "tool_name": tool_name,
            "tool_version": "",
            "provider": provider,
            "model": _text(builder.get("model")),
            "model_source": "planned" if _text(builder.get("model")) else "missing",
            "version_source": "missing",
            "integration": "local_authoring_experiment",
            "lens": "implementation",
            "source": "code-mower-builder-experiment",
            "executor": _text(executor.get("type")),
            "code_mower_version": __version__,
        },
        "metrics": {},
        "dimensions": {
            "run_id": _text(value.get("run_id")),
            "experiment_id": _text(value.get("experiment_id")),
            "task_id": _text(value.get("task_id")),
            "task_class": _text(value.get("task_class")),
            "branch": _text(value.get("branch")),
            "pr_url": _text(value.get("pull_request")),
            "executor_type": _text(executor.get("type")),
            "executor_dry_run": bool(executor.get("dry_run")),
            "executor_exit_code": executor.get("exit_code"),
            "command_arg_count": command.get("arg_count"),
            "command_argv_sha256": _text(command.get("argv_sha256")),
            "command_output_capture": "disabled",
            "privacy_excluded_content": [
                "source_code",
                "raw_diffs",
                "raw_model_transcripts",
                "raw_stdout_stderr",
                "auth_probe_output",
                "secrets",
            ],
            "review_policy": (
                "builder experiment provenance is authoring evidence; Code Mower "
                "reviewer lanes still decide merge readiness"
            ),
        },
    }
    if elapsed_seconds is not None:
        event["metrics"]["elapsed_seconds"] = elapsed_seconds
    return validate_cloud_event(event)


def artifact_event_from_dict(
    value: Mapping[str, Any],
    event_type: str,
) -> dict[str, Any] | None:
    """Convert a local artifact dict via the generic artifact chain.

    Covers ``code_mower.authoringRun.v1`` builder-run artifacts and
    ``code_mower.adoptionResult.v1`` adoption results, the two artifact
    formats cloud dogfood already converts. Window observations are not
    handled here; callers try the window converter separately. Returns
    ``None`` when the input is not a recognized artifact for ``event_type``.
    """

    return _builder_event_from_authoring_run(
        value, event_type
    ) or adoption_event_from_result_dict(value, event_type)


def normalize_event(value: dict[str, Any], event_type: str) -> dict[str, Any]:
    validate_metadata_payload(value)
    normalized = dict(value)
    normalized["schema"] = str(normalized.get("schema") or EVENT_SCHEMA)
    if normalized["schema"] != EVENT_SCHEMA:
        raise CloudBundleError(
            f"unsupported event schema {normalized['schema']!r}; expected {EVENT_SCHEMA}"
        )
    normalized["event_type"] = safe_event_type(
        str(normalized.get("event_type") or event_type)
    )
    normalized["event_id"] = str(normalized.get("event_id") or uuid.uuid4())
    normalized["created_at"] = str(normalized.get("created_at") or utc_now())
    for key in (
        "repo_slug",
        "team_id",
        "install_id",
        "source",
        "provider",
        "lens",
        "status",
    ):
        normalized[key] = str(normalized.get(key) or "")
    metrics = normalized.get("metrics")
    if metrics is None:
        normalized["metrics"] = {}
    elif not isinstance(metrics, dict):
        raise CloudBundleError("structured event metrics must be an object")
    dimensions = normalized.get("dimensions")
    if dimensions is None:
        normalized["dimensions"] = {}
    elif not isinstance(dimensions, dict):
        raise CloudBundleError("structured event dimensions must be an object")
    if normalized.get("tool") is None and normalized["event_type"] in {
        "lane_policy_snapshot",
        ADOPTION_RUN_EVENT_TYPE,
        PR_OUTCOME_EVENT_TYPE,
        PRODUCTIVITY_EVENT_TYPE,
        REVIEWER_FINDING_OUTCOME_EVENT_TYPE,
        CONTROL_SURFACE_SUMMARY_EVENT_TYPE,
        "value_report_snapshot",
    }:
        normalized["tool"] = build_code_mower_tool_provenance(
            source=normalized.get("source") or f"code-mower {normalized['event_type']}",
            version=__version__,
            role="reporter",
        )
    tool = normalize_tool_provenance(normalized.get("tool"), event=normalized)
    normalized["tool"] = tool
    if not normalized["provider"] and tool.get("provider"):
        normalized["provider"] = tool["provider"]
    if not normalized["lens"] and tool.get("lens"):
        normalized["lens"] = tool["lens"]
    return validate_cloud_event(normalized)


def parse_event_file_candidates(text: str, path: Path) -> list[Any]:
    """Parse raw JSON/JSONL event-file candidates.

    Shared by the generic event loader and the productivity-window loader so
    JSON/JSONL parsing fixes cannot drift between the two paths. Returns the
    raw decoded items (object for a single document, members for an array or
    JSONL stream); callers keep their own per-item conversion and safe
    diagnostics. Raises the normal safe :class:`CloudBundleError` on bad
    lines or scalar documents.
    """

    if not text.strip():
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = []
        for line_number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                parsed.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise CloudBundleError(
                    f"event file {path} line {line_number} is not JSON"
                ) from exc
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        return list(parsed)
    raise CloudBundleError(
        f"event file must contain an object, array, or JSONL: {path}"
    )


def load_event_file(
    path: Path,
    event_type: str,
    *,
    repo_slug: str = "",
    team_id: str = "",
    install_id: str = "",
    source: str = "",
) -> list[dict[str, Any]]:
    """Load normalized events from a JSON/JSONL file.

    Window observations (``code_mower.productivityWindow.v1``) convert
    deterministically, filling an empty observation repo slug from
    ``repo_slug`` exactly as repo-sync does; already-normalized events pass
    through unchanged.
    """

    resolved = path.expanduser()
    if not resolved.is_file():
        raise CloudBundleError(f"event file does not exist or is not a file: {resolved}")
    try:
        text = resolved.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise CloudBundleError(f"event file is not UTF-8 text: {resolved}") from exc
    except OSError as exc:
        raise CloudBundleError(f"unable to read event file {resolved}: {exc}") from exc
    parsed_events = parse_event_file_candidates(text, resolved)
    events: list[dict[str, Any]] = []
    for item in parsed_events:
        if not isinstance(item, dict):
            raise CloudBundleError(
                f"event file contains a non-object event: {resolved}"
            )
        # Deferred import: productivity_windows only needs events lazily, and
        # events must not import it at module load.
        from .productivity_windows import productivity_window_event_from_dict

        events.append(
            artifact_event_from_dict(item, event_type)
            or productivity_window_event_from_dict(
                item,
                event_type,
                repo_slug=repo_slug,
                team_id=team_id,
                install_id=install_id,
                source=source,
            )
            or normalize_event(item, event_type)
        )
    return events


def parse_event_args(
    values: list[str],
    *,
    repo_slug: str = "",
    team_id: str = "",
    install_id: str = "",
    source: str = "",
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for raw in values:
        if "=" not in raw:
            raise CloudBundleError(
                "--event entries must use EVENT_TYPE=PATH, for example reviewer_run=run.json"
            )
        event_type, path_text = raw.split("=", 1)
        events.extend(
            load_event_file(
                Path(path_text),
                safe_event_type(event_type),
                repo_slug=repo_slug,
                team_id=team_id,
                install_id=install_id,
                source=source,
            )
        )
    if len(events) > MAX_EVENT_COUNT:
        raise CloudBundleError(
            f"too many events: {len(events)}; max {MAX_EVENT_COUNT}"
        )
    return events
