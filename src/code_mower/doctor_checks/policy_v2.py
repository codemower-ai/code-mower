"""Offline policy spec v2 validation and zero-workflow diagnostics."""

from pathlib import Path
from typing import Any, Mapping

from code_mower import config
from .audit_limits import check_effective_audit_limits
from .models import STATUS_FAIL, STATUS_PASS, STATUS_WARN, DoctorCheck, DoctorReport

_CHECK = "policy.v2_zero_workflow"


def is_policy_v2_path(path: Path) -> bool:
    return path.name == "policy.yml" and path.parent.name == ".code-mower"


def find_obsolete_zero_workflows(repo_root: Path) -> tuple[tuple[str, ...], str | None]:
    from code_mower.onboarding_v2 import ZERO_WORKFLOW_OBSOLETE_WORKFLOWS

    workflows = repo_root / ".github/workflows"
    obsolete = []
    try:
        if workflows.parent.is_symlink() or workflows.is_symlink():
            return (), "symlinked .github/workflows directory cannot be safely inspected"
        if not workflows.exists():
            return (), None
        if not workflows.is_dir():
            return (), ".github/workflows is not a directory"
        for entry in sorted(workflows.iterdir()):
            if not entry.is_symlink() and entry.is_dir():
                continue
            if entry.suffix.lower() in {".yml", ".yaml"} and f"{entry.stem.lower()}.yml" in ZERO_WORKFLOW_OBSOLETE_WORKFLOWS:
                obsolete.append(f".github/workflows/{entry.name}")
    except OSError as exc:
        return (), f"cannot inspect .github/workflows ({type(exc).__name__})"
    return tuple(obsolete), None


def check_policy_v2_zero_workflow(compiled: Mapping[str, Any], *, repo_root: Path) -> DoctorCheck:
    raw = compiled.get("gate", {}).get("publisher")
    if raw not in ("actions", "cloud_app"):
        raise config.ConfigError("gate.publisher must be actions or cloud_app")
    publisher = "github_actions" if raw == "actions" else raw
    audit = compiled["audit"]
    preset = audit["policy_profile"]
    detail = {
        "config_format": "policy_v2", "preset": preset, "gate_publisher": publisher,
        "lanes": list(compiled["lanes"]), "blocking_severities": audit["blocker_severities"],
        "p2_round_limit": audit["p2_round_limit"], "protected_paths": audit["protected_paths"],
        "budgets": {k: audit[k] for k in ("max_diff_bytes", "max_pr_lines", "budget_usd") if k in audit},
        "obsolete_workflows": [], "zero_workflow_clean": None,
    }
    active = f"policy spec v2 active (preset={preset}, gate_publisher={publisher}"
    if publisher == "github_actions":
        return DoctorCheck(_CHECK, STATUS_PASS, active + ")", detail=detail)
    obsolete, scan_error = find_obsolete_zero_workflows(repo_root)
    detail.update(obsolete_workflows=list(obsolete), zero_workflow_clean=not (obsolete or scan_error))
    if scan_error:
        return DoctorCheck(
            _CHECK, STATUS_WARN, f"{active}): {scan_error}", detail={**detail, "scan_error": scan_error},
            remediation="Ensure .github/workflows is a readable, non-symlink directory and rerun doctor.",
        )
    if obsolete:
        return DoctorCheck(
            _CHECK, STATUS_WARN, f"policy spec v2 active (gate_publisher=cloud_app) with {len(obsolete)} "
            "obsolete control-plane workflow(s): " + ", ".join(obsolete), detail=detail,
            remediation="Remove obsolete legacy control-plane workflow(s) listed above (or run "
            "`code-mower init --zero-workflow`) so the Hosted Cloud App is the sole gate publisher.",
        )
    return DoctorCheck(_CHECK, STATUS_PASS, active + ", 0 obsolete workflows)", detail=detail)


def run_policy_v2_doctor(
    *, policy_path: Path, repo_root: Path, provider_templates_path: Path, profile: str | None = None,
) -> DoctorReport:
    try:
        if policy_path.parent.is_symlink() or policy_path.is_symlink():
            raise config.ConfigError(".code-mower and policy.yml must not be symlinks")
        compiled, _, source = config.load_repo_config_with_source(repo_root, config_path=policy_path)
        if source != "policy_v2":
            raise config.ConfigError("expected policy spec v2")
        if issues := config.validate_config(compiled):
            raise config.ConfigError(config._format_issues(issues))
        checks = (
            DoctorCheck("config.validate", STATUS_PASS, "policy spec v2 validates", detail={"config_format": source}),
            check_policy_v2_zero_workflow(compiled, repo_root=repo_root),
            check_effective_audit_limits(compiled),
        )
    except (config.ConfigError, OSError, ValueError) as exc:
        checks = (DoctorCheck(
            _CHECK, STATUS_FAIL, f"invalid .code-mower/policy.yml: {exc}",
            detail={"config_format": "policy_v2", "valid": False},
            remediation="Fix `.code-mower/policy.yml` or regenerate it with `code-mower init --zero-workflow`.",
        ),)
    return DoctorReport(str(policy_path), str(provider_templates_path), profile, checks)
