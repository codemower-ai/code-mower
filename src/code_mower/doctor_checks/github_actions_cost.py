"""GitHub Actions private-repo cost heuristics."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Sequence

from .common import (
    ACTIONS_COST_SAMPLE_MAX,
    DoctorCheck,
    STATUS_PASS,
    STATUS_WARN,
)
from .github_api import _github_api_json
from .github_actions_cost_summary import summarize_actions_cost_runs


def find_lever3_obsolete_workflows(
    *, repo_root: str | Path | None = None, workflow_runs: Sequence[Any] = (),
) -> list[str]:
    """Use run history only when there is no local checkout."""
    from ..onboarding_v2 import ZERO_WORKFLOW_OBSOLETE_WORKFLOWS

    prefix = ".github/workflows/"
    if repo_root is None:
        paths = (run.get("path") for run in workflow_runs if isinstance(run, Mapping))
    else:
        try:
            workflows = Path(repo_root).resolve() / prefix
            if any(p.is_symlink() or not p.is_dir() for p in (workflows.parent, workflows)):
                return []
            paths = [prefix + p.name for p in sorted(workflows.iterdir()) if not p.is_symlink() and p.is_file()]
        except OSError:
            return []
    found: dict[str, str] = {}
    for path in paths:
        if isinstance(path, str) and path.startswith(prefix):
            stem, _, ext = path.removeprefix(prefix).lower().rpartition(".")
            if ext in {"yml", "yaml"} and f"{stem}.yml" in ZERO_WORKFLOW_OBSOLETE_WORKFLOWS:
                found.setdefault(path.lower(), path)
    return sorted(found.values())


def build_lever3_zero_workflow_recommendation(
    *, repo_root: str | Path | None = None, gate_publisher: str | None = None,
    private: bool = False, workflow_runs: Sequence[Any] = (),
) -> dict[str, Any]:
    publisher = (gate_publisher or "").strip().lower() or None
    removable = find_lever3_obsolete_workflows(repo_root=repo_root, workflow_runs=workflow_runs)
    applicable = bool(removable) and (publisher == "cloud_app" or private)
    return {
        "applicable": applicable,
        "gate_publisher": publisher,
        "recommended_mode": "zero_workflow" if applicable else None,
        "recommended_profile": "active_pr_ops" if applicable else None,
        "removable_workflows": removable,
        "removable_workflow_count": len(removable),
        "recommendation": (
            "Migrate to Hosted Cloud App zero_workflow mode with active_pr_ops "
            f"and remove {', '.join(removable)}."
        ) if applicable else None,
    }


def _check_actions_cost_sample(
    *,
    gh_path: str,
    slug: str,
    private: bool,
    http_timeout: int,
    sample_limit: int,
    repo_root: str | Path | None = None,
    gate_publisher: str | None = None,
) -> DoctorCheck:
    bounded_limit = max(1, min(sample_limit, ACTIONS_COST_SAMPLE_MAX))
    runs_payload, runs_detail = _github_api_json(
        gh_path,
        f"repos/{slug}/actions/runs?per_page={bounded_limit}",
        http_timeout=http_timeout,
    )
    if runs_payload is None:
        return DoctorCheck(
            name="github.actions.cost_sample",
            status=STATUS_WARN,
            message=f"could not sample recent GitHub Actions usage for {slug}",
            detail={"repo": slug, **runs_detail},
            remediation=(
                "Verify gh auth can read Actions run metadata. Private repos "
                "should periodically inspect Actions usage metrics after enabling "
                "hosted or informational lanes."
            ),
        )

    raw_runs = runs_payload.get("workflow_runs")
    if not isinstance(raw_runs, list):
        return DoctorCheck(
            name="github.actions.cost_sample",
            status=STATUS_WARN,
            message=f"Actions usage response for {slug} did not include workflow_runs",
            detail={"repo": slug},
        )

    detail = summarize_actions_cost_runs(
        raw_runs,
        slug=slug,
        private=private,
        bounded_limit=bounded_limit,
    )
    lever3 = build_lever3_zero_workflow_recommendation(
        repo_root=repo_root, gate_publisher=gate_publisher, private=private, workflow_runs=raw_runs,
    )
    detail["lever3_zero_workflow"] = lever3
    sample_size = int(detail["sampled_runs"])
    metadata_run_count = int(detail["metadata_workflow_runs"])
    schedule_runs = int(detail["schedule_runs"])
    if not sample_size and not lever3["applicable"]:
        return DoctorCheck(
            name="github.actions.cost_sample",
            status=STATUS_PASS,
            message=f"{slug} has no recent Actions runs in the sampled window",
            detail=detail,
        )

    noisy_metadata = private and metadata_run_count >= max(5, int(sample_size * 0.2))
    scheduled_private = private and schedule_runs > 0
    if noisy_metadata or scheduled_private or lever3["applicable"]:
        reasons: list[str] = []
        if noisy_metadata:
            reasons.append(
                f"{metadata_run_count}/{sample_size} sampled runs look like "
                "metadata or reviewer labeler workflows"
            )
        if scheduled_private:
            reasons.append(f"{schedule_runs} sampled runs were scheduled")
        recommendation = lever3["recommendation"]
        if recommendation:
            reasons.append(f"Lever-3 removable workflows: {', '.join(lever3['removable_workflows'])}")
        source = "private-repo Actions sample" if private and sample_size else "Actions configuration"
        return DoctorCheck(
            name="github.actions.cost_sample",
            status=STATUS_WARN,
            message=(
                f"{slug} {source} suggests avoidable spend: "
                f"{'; '.join(reasons)}"
            ),
            detail=detail,
            remediation=(
                "Prefer label, trusted-comment, or workflow_dispatch triggers for "
                "optional hosted reviewers; add job-level if guards before checkout; "
                "keep informational lanes out of branch protection."
                + (f" {recommendation}" if recommendation else "")
            ) if noisy_metadata or scheduled_private else recommendation,
        )

    return DoctorCheck(
        name="github.actions.cost_sample",
        status=STATUS_PASS,
        message=f"{slug} recent Actions sample has no obvious private-repo cost traps",
        detail=detail,
    )
