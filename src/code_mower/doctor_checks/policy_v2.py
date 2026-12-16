"""Offline policy spec v2 validation and zero-workflow diagnostics."""

from pathlib import Path
from typing import Any, Mapping, Sequence

from code_mower import config
from .audit_limits import check_effective_audit_limits
from .models import STATUS_FAIL, STATUS_PASS, STATUS_WARN, DoctorCheck, DoctorReport

_CHECK = "policy.v2_zero_workflow"


def find_obsolete_zero_workflows(repo_root: Path) -> tuple[tuple[str, ...], str | None]:
    from code_mower.onboarding_v2 import ZERO_WORKFLOW_OBSOLETE_WORKFLOWS

    workflows = repo_root / ".github/workflows"
    try:
        if workflows.parent.is_symlink() or workflows.is_symlink():
            return (), "symlinked .github/workflows directory cannot be safely inspected"
        return tuple(
            f".github/workflows/{entry.name}" for entry in sorted(workflows.iterdir())
            if entry.suffix.lower() in {".yml", ".yaml"} and f"{entry.stem.lower()}.yml" in ZERO_WORKFLOW_OBSOLETE_WORKFLOWS
            and (entry.is_symlink() or not entry.is_dir())
        ), None
    except FileNotFoundError:
        return (), None
    except OSError as exc:
        return (), f"cannot inspect .github/workflows ({type(exc).__name__})"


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
        detail["scan_error"] = scan_error
        message = f"{active}): {scan_error}"
        remediation = "Ensure .github/workflows is a readable, non-symlink directory and rerun doctor."
    elif obsolete:
        message = f"{active}) with {len(obsolete)} obsolete control-plane workflow(s): " + ", ".join(obsolete)
        remediation = "Remove the listed obsolete workflows or run `code-mower init --zero-workflow`."
    else:
        return DoctorCheck(_CHECK, STATUS_PASS, active + ", 0 obsolete workflows)", detail=detail)
    return DoctorCheck(_CHECK, STATUS_WARN, message, detail=detail, remediation=remediation)


def run_policy_v2_doctor(
    *, policy_path: Path, repo_root: Path, provider_templates_path: Path, profile: str | None = None,
    unsupported_flags: Sequence[str] = (),
) -> DoctorReport:
    if unsupported_flags:
        check = DoctorCheck(
            _CHECK, STATUS_FAIL, "Policy v2 does not support: " + ", ".join(unsupported_flags),
            detail={"config_format": "policy_v2", "unsupported_flags": list(unsupported_flags)},
            remediation="Run `code-mower doctor` without legacy v1 stage flags, or pass "
            "`--config code-mower.yml` for legacy v1 diagnostics.",
        )
        return DoctorReport(str(policy_path), str(provider_templates_path), profile, (check,))
    try:
        if policy_path.parent.is_symlink() or policy_path.is_symlink():
            raise config.ConfigError(".code-mower and policy.yml must not be symlinks")
        try:
            policy_path.resolve().relative_to(repo_root.resolve())
        except ValueError as exc:
            raise config.ConfigError("policy path escapes repository root") from exc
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
    except (config.ConfigError, OSError, ValueError, RuntimeError) as exc:
        checks = (DoctorCheck(
            _CHECK, STATUS_FAIL, f"invalid .code-mower/policy.yml: {exc}",
            detail={"config_format": "policy_v2", "valid": False},
            remediation="Fix `.code-mower/policy.yml` or regenerate it with `code-mower init --zero-workflow`.",
        ),)
    return DoctorReport(str(policy_path), str(provider_templates_path), profile, checks)
