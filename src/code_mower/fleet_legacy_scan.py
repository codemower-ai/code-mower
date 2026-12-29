"""Legacy workflow detection for `doctor --fleet` (v4.0 zero-workflow)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import onboarding_v2

_LEGACY_MANAGED_WORKFLOW_NAMES = frozenset({
    *onboarding_v2.ZERO_WORKFLOW_OBSOLETE_WORKFLOWS,
    *onboarding_v2.ZERO_WORKFLOW_LOCAL_CLI_AUDIT_WORKFLOWS,
    "code-mower.yml",
    "cloud-audit-ubuntu.yml",
    "dispatch-lanes.yml",
    "lane-mac-runner.yml",
    "antigravity-shadow-audit.yml",
    "antigravity-cli-clear-stale.yml",
    "devin-clear-stale.yml",
    "devin-audit-bridge.yml",
    "cursor-cloud-agent-audit-bridge.yml",
    "local-llm-audit.yml",
    "builder-lineage-producer.yml",
})


def _is_legacy_cm_workflow_name(path: str) -> bool:
    name = Path(path).name.lower()
    if not name.endswith((".yml", ".yaml")):
        return False
    canonical = f"{name[:-5] if name.endswith('.yaml') else name[:-4]}.yml"
    return canonical in _LEGACY_MANAGED_WORKFLOW_NAMES


def _is_cm_uses(raw: Any) -> bool:
    return isinstance(raw, str) and raw.strip().lower().startswith((
        "codemower-ai/code-mower/.github/workflows/",
        "codemower-ai/code-mower@",
    ))


def _workflow_has_cm_invocation(doc: Any) -> bool:
    """Return True if any job or step `uses:` references `codemower-ai/code-mower`."""
    if not isinstance(doc, Mapping):
        return False
    jobs = doc.get("jobs")
    if not isinstance(jobs, Mapping):
        return False
    for job in jobs.values():
        if not isinstance(job, Mapping):
            continue
        if _is_cm_uses(job.get("uses")):
            return True
        steps = job.get("steps")
        if isinstance(steps, list) and any(
            isinstance(step, Mapping) and _is_cm_uses(step.get("uses"))
            for step in steps
        ):
            return True
    return False
