"""Legacy workflow detection for `doctor --fleet` (v4.0 zero-workflow)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import re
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
_LEGACY_WORKFLOW_TITLES = frozenset({
    "code mower gate",
    "code mower local cli audits",
    "code mower local audit publication",
    "code mower local audit request",
    "code mower agent pr labeler",
    "code mower fix-round dispatch",
    "code mower claude clear stale audits",
    "code mower codex clear stale audits",
    "code mower clear stale audits",
    "claude audit labeler",
    "codex audit labeler",
    "code mower cloud audits (ubuntu)",
    "code mower audit label cleanup",
    "code mower gate health",
    "code mower pr ops",
    "code mower weekly status",
    "code mower owner notify",
    "antigravity shadow audit",
    "dispatch lanes",
    "mac lane runner",
    "staged lineage attribution",
    "devin audit bridge",
    "cursor cloud agent audit bridge",
})
_LEGACY_WORKFLOW_ENV_PREFIXES = (
    "CODE_MOWER_STANDALONE_",
    "CODE_MOWER_LOCAL_AUDIT_",
    "CODE_MOWER_GATE_",
    "CODE_MOWER_AGENT_PR_",
    "CODE_MOWER_FIX_ROUND_",
)
_LEGACY_WORKFLOW_ENV_KEYS = frozenset({
    "CODE_MOWER_EMBEDDED_GATE",
    "CODE_MOWER_PUBLICATION_CONFIG",
    "CODE_MOWER_AUDIT_STAGE_PATH",
    "CODE_MOWER_AUTHOR_EXCLUSION_JSON",
    "CODE_MOWER_BUILDER_LANES_JSON",
    "CODE_MOWER_MAX_WIP",
    "CODE_MOWER_READY_LABEL",
    "CODE_MOWER_OWNER_LABELS_JSON",
    "CODE_MOWER_TRUSTED_AUTHORS_JSON",
    "CODE_MOWER_TRUSTED_AUTHORS_JSON_OVERRIDE",
})
_LEGACY_RUNNER_LABELS = frozenset({"code-mower-audit", "code-mower-lane"})
_HOSTED_BRIDGE_ENV_KEYS = frozenset({"PR_NUMBER", "EXPECTED_HEAD_SHA", "NEEDS_LABEL"})
_LEGACY_RUN_RE = re.compile(
    r"(?:"
    r"(?:^|[\s/\\'\"`;&|(])(?:code-mower(?:\.exe)?|code_mower(?:\.cli)?)[ \t]+"
    r"(?:codex-audit|claude-audit|antigravity-cli|gemini-cli|devin-cli-audit|coderabbit-cli|grok-build|hermes-cli|muse-cli|gate-health|local-llm[ \t]+audit)"
    r"(?=$|[\s'\"`;&|)])"
    r"|(?:^|[\s'\"`;&|(])code_mower\.(?:codex_audit_pr|claude_audit_pr|antigravity_cli_audit_pr|gemini_cli_audit_pr|devin_cli_audit_pr|coderabbit_cli_audit_pr|grok_build_audit_pr|hermes_cli_audit_pr|muse_cli_audit_pr|local_llm_audit_pr|gate_health)(?=$|[\s'\"`;&|)])"
    r"|(?:^|[\s/\\'\"`;&|(])(?:run_(?:codex|claude|antigravity_cli|antigravity|gemini_cli|devin_cli|coderabbit_cli|grok_build|hermes_cli|muse_cli|local_llm)_audit_pr\.sh|run_code_mower_gate\.sh|(?:codex|claude|antigravity_cli|gemini_cli|devin_cli|coderabbit_cli|grok_build|hermes_cli|muse_cli|local_llm)_audit_pr\.py)(?=$|[\s'\"`;&|)])"
    r"|(?:^|[;&|])[ \t]*(?:(?:export|env)[ \t]+)?(?:[A-Za-z_][A-Za-z0-9_]*=[^\s;&|]+[ \t]+)*CODE_MOWER_STANDALONE_[A-Z0-9_]*="
    r")"
)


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


def _env_has_legacy_cm_key(env_map: Any) -> bool:
    return isinstance(env_map, Mapping) and any(
        isinstance(k, str) and ((norm := k.strip().upper()).startswith(_LEGACY_WORKFLOW_ENV_PREFIXES) or norm in _LEGACY_WORKFLOW_ENV_KEYS)
        for k in env_map
    )


def _label_seq_has_cm_runner(raw: Any) -> bool:
    if isinstance(raw, str):
        return raw.strip().lower() in _LEGACY_RUNNER_LABELS
    if isinstance(raw, list):
        return any(isinstance(v, str) and v.strip().lower() in _LEGACY_RUNNER_LABELS for v in raw)
    return False


def _runs_on_has_cm_label(raw: Any) -> bool:
    if isinstance(raw, Mapping):
        return _label_seq_has_cm_runner(raw.get("labels")) or _label_seq_has_cm_runner(raw.get("group"))
    return _label_seq_has_cm_runner(raw)


def _step_is_hosted_bridge(step: Mapping[str, Any]) -> bool:
    if not (
        isinstance(sn := step.get("name"), str)
        and (low := " ".join(sn.split()).lower()).startswith("requeue ")
        and low.endswith(" hosted review")
    ):
        return False
    env_map = step.get("env")
    return isinstance(env_map, Mapping) and _HOSTED_BRIDGE_ENV_KEYS.issubset(
        {k.strip().upper() for k in env_map if isinstance(k, str)}
    )


def _run_has_legacy_cm_cmd(run_s: str) -> bool:
    return any(
        _LEGACY_RUN_RE.search(line)
        for line in run_s.splitlines()
        if (stripped := line.strip()) and not stripped.startswith("#")
    )


def _workflow_has_cm_invocation(doc: Any) -> bool:
    """Return True if YAML structure or direct `run:` lines indicate a legacy Code Mower workflow."""
    if not isinstance(doc, Mapping):
        return False
    wf_norm = " ".join(doc["name"].split()).lower() if isinstance(doc.get("name"), str) else ""
    if wf_norm in _LEGACY_WORKFLOW_TITLES or _env_has_legacy_cm_key(doc.get("env")):
        return True
    jobs = doc.get("jobs")
    if not isinstance(jobs, Mapping):
        return False
    for job in jobs.values():
        if not isinstance(job, Mapping):
            continue
        if (
            (isinstance(j_name := job.get("name"), str) and j_name.strip().lower() == "code-mower/gate")
            or _runs_on_has_cm_label(job.get("runs-on"))
            or _is_cm_uses(job.get("uses"))
            or _env_has_legacy_cm_key(job.get("env"))
        ):
            return True
        steps = job.get("steps")
        if isinstance(steps, list) and any(
            isinstance(step, Mapping)
            and (
                _is_cm_uses(step.get("uses"))
                or _env_has_legacy_cm_key(step.get("env"))
                or _step_is_hosted_bridge(step)
                or (isinstance(run_s := step.get("run"), str) and _run_has_legacy_cm_cmd(run_s))
            )
            for step in steps
        ):
            return True
    return False
