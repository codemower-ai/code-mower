"""Offline policy spec v2 validation and zero-workflow diagnostics."""

from dataclasses import replace
from pathlib import Path
import subprocess
from typing import Any, Mapping, Sequence

from code_mower import config, provider_templates
from .adoption import detect_repo_slug
from .audit_limits import check_effective_audit_limits
from .common import ACTIONS_COST_SAMPLE_DEFAULT, OBSERVER_ADOPTION_POSTURES
from .devin import (
    check_devin_readiness,
    devin_readiness_selected,
    devin_selection_ambiguity,
)
from .github import check_github_setup
from .models import STATUS_FAIL, STATUS_PASS, STATUS_WARN, DoctorCheck, DoctorReport
from .provider_local_cli import check_local_cli, check_local_cli_probe
from .provider_probe_trust import trusted_cli_spec
from .runtime import check_github_auth_surface, check_python_runtime, check_ripgrep

_CHECK = "policy.v2_zero_workflow"
_trusted_v2_cli_spec = trusted_cli_spec


def _is_git_checkout_root(repo_root: Path) -> bool:
    resolved = repo_root.resolve()
    git_entry = resolved / ".git"
    if not git_entry.exists() or git_entry.is_symlink():
        return False
    try:
        completed = subprocess.run(
            ["git", "-C", str(resolved), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=False, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0 and bool(out := completed.stdout.strip()) and Path(out).resolve() == resolved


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
    unsupported_flags: Sequence[str] = (), repo_slug: str = "", repo_source: str = "", adoption: bool = False,
    adoption_posture: str = "reviewer-gate", devin: bool = False, probe_runtime: bool = False, github: bool = False, http_timeout: int = 5,
    actions_cost_sample: int = ACTIONS_COST_SAMPLE_DEFAULT, gate_app_id: int | None = None,
    fix_branch_protection: bool = False, fix_branch_protection_dry_run: bool = False,
    branch_protection_stage: str | None = None, shareable: bool = False,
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
        checks: list[DoctorCheck] = [
            DoctorCheck("config.validate", STATUS_PASS, "policy spec v2 validates", detail={"config_format": source}),
            check_policy_v2_zero_workflow(compiled, repo_root=repo_root),
            check_effective_audit_limits(compiled),
        ]
    except (config.ConfigError, OSError, ValueError, RuntimeError) as exc:
        return DoctorReport(str(policy_path), str(provider_templates_path), profile, (DoctorCheck(
            _CHECK, STATUS_FAIL, f"invalid .code-mower/policy.yml: {exc}",
            detail={"config_format": "policy_v2", "valid": False},
            remediation="Fix `.code-mower/policy.yml`, or remove the invalid file and regenerate it with `code-mower init --preset team --apply`.",
        ),))

    compiled_lanes = compiled.get("lanes")
    effective_lanes = [(str(k), v) for k, v in sorted(compiled_lanes.items()) if isinstance(v, Mapping)] if isinstance(compiled_lanes, Mapping) else []

    if (adoption and adoption_posture == "reviewer-gate") or probe_runtime:
        checks.extend((check_python_runtime(), check_github_auth_surface(probe_runtime=probe_runtime, http_timeout=http_timeout), check_ripgrep()))
        try:
            if provider_templates_path.is_symlink() or not provider_templates_path.is_file() or provider_templates_path.stat().st_size > config.MAX_TRUSTED_CONFIG_BYTES:
                raise config.ConfigError(f"{provider_templates_path} must be a regular file <= {config.MAX_TRUSTED_CONFIG_BYTES}B")
            provider_templates.load_provider_templates(provider_templates_path)
        except (OSError, config.ConfigError, ValueError, TypeError) as exc:
            checks.append(DoctorCheck("provider_templates.load", STATUS_FAIL, f"cannot load provider templates: {exc}", remediation="Run from the repository root, install the packaged templates, or pass a readable --provider-templates path."))
            return DoctorReport(str(policy_path), str(provider_templates_path), profile, tuple(checks))
        for lane_id, _ in (() if adoption_posture in OBSERVER_ADOPTION_POSTURES else effective_lanes):
            if (cli_lane := _trusted_v2_cli_spec(lane_id)) is None:
                continue
            checks.append(check_local_cli(lane_id, cli_lane))
            if probe_runtime:
                checks.append(check_local_cli_probe(lane_id, cli_lane, probe_runtime=True, http_timeout=http_timeout))

    lane_ids = tuple(lane_id for lane_id, _ in effective_lanes)
    devin_transport = devin_readiness_selected(compiled, lanes=lane_ids, profile=profile)
    devin_ambiguous = devin_transport is None and bool(devin_selection_ambiguity(compiled, lanes=lane_ids, profile=profile))
    if devin or devin_transport or devin_ambiguous:
        devin_repo_slug = repo_slug or (detect_repo_slug(repo_root) if (adoption and _is_git_checkout_root(repo_root)) else "")
        devin_checks = check_devin_readiness(
            config=compiled, lanes=lane_ids, repo_slug=devin_repo_slug, transport=devin_transport,
            include_unselected=devin and not (devin_transport or devin_ambiguous),
            config_profile=profile, config_path=str(policy_path), config_source="policy_v2",
            effective_lanes=effective_lanes, adoption_posture=adoption_posture,
        )
        if not (devin_transport or devin_ambiguous):
            v2_posture_actions = [
                "local CLI: configure devin-cli in a legacy v1 config, install `devin` on PATH "
                "(or set CODE_MOWER_DEVIN_CLI_COMMAND), and run `devin auth login` in a trusted environment",
                "hosted API: configure devin-api-v3 in a legacy v1 config, then set service-user "
                "DEVIN_API_KEY, opaque DEVIN_ORG_ID, and the exact OWNER/REPO in CODE_MOWER_DEVIN_REPOSITORIES",
                "unavailable: keep the configured policy v2 lanes; report the unavailable capability "
                "and hand the work to a selected participant instead of substituting a product",
            ]
            v2_overrides: dict[str, dict[str, Any]] = {
                "provider.devin.selection": {
                    "remediation": (
                        "Policy spec v2 (.code-mower/policy.yml) does not configure Devin lanes; "
                        "to inspect an active Devin posture, run doctor with a legacy config "
                        "that selects Devin."
                    ),
                },
                "provider.devin.postures": {
                    "message": (
                        "Devin is not selected in policy spec v2 (.code-mower/policy.yml); "
                        "optional Devin postures and their next actions: "
                        + "; ".join(v2_posture_actions)
                    ),
                    "remediation": (
                        "Policy spec v2 (.code-mower/policy.yml) does not select Devin postures; "
                        "use a Devin-configured legacy config to verify local `devin-cli` or "
                        "hosted `devin-api-v3` readiness."
                    ),
                },
            }
            devin_checks = [
                replace(
                    c,
                    **v2_overrides[c.name],
                    **(
                        {"detail": {**(c.detail or {}), "config_format": "policy_v2", "next_actions": list(v2_posture_actions)}}
                        if c.name == "provider.devin.postures"
                        else {}
                    ),
                )
                if c.name in v2_overrides
                else c
                for c in devin_checks
            ]
        checks.extend(devin_checks)

    if github or adoption or fix_branch_protection or gate_app_id is not None:
        is_checkout_root = _is_git_checkout_root(repo_root)
        inferred_slug = detect_repo_slug(repo_root) if is_checkout_root else ""
        target_slug = repo_slug or inferred_slug
        if not target_slug:
            checks.append(DoctorCheck(
                "github.repositories", STATUS_FAIL if fix_branch_protection else STATUS_WARN,
                "no target repository could be inferred for GitHub checks",
                detail={"config_format": "policy_v2", **({"fix_aborted": True, "reason": "repo_slug_unresolved"} if fix_branch_protection else {})},
                remediation="Pass `--repo OWNER/REPO` or run from a verified Git repository root with an `origin` remote.",
            ))
            return DoctorReport(str(policy_path), str(provider_templates_path), profile, tuple(checks))
        resolved_repo_source = repo_source or "git_remote"
        norm_slug = target_slug.strip().lower()
        placeholder_repo_target = norm_slug == "owner/example" or "todo_" in norm_slug
        cross_repo = bool(repo_slug) and norm_slug != inferred_slug.strip().lower()
        effective_config: dict[str, Any] = {**{k: v for k, v in compiled.items() if not (cross_repo and k in {"gate", "branch_protection", "owner_surface"})}, "repositories": [{"slug": target_slug, "default_branch": "main"}]}
        if gate_app_id is not None:
            effective_config["owner_surface"] = {**(effective_config["owner_surface"] if isinstance(effective_config.get("owner_surface"), Mapping) else {}), "gate_app_id": gate_app_id}
        wf_dir = repo_root / ".github/workflows"
        try:
            wf_safe = not wf_dir.parent.is_symlink() and not wf_dir.is_symlink()
        except OSError:
            wf_safe = False
        safe_repo_root = repo_root if (not cross_repo and is_checkout_root and wf_safe) else None
        checks.extend(check_github_setup(
            config=effective_config, lanes=effective_lanes, http_timeout=http_timeout, actions_cost_sample=actions_cost_sample,
            adoption=adoption, adoption_posture=adoption_posture, shareable=shareable, repo_root=safe_repo_root,
            repo_source=resolved_repo_source, checkout_repo_slug=(inferred_slug if is_checkout_root else ""),
            fallback_checkout_root=safe_repo_root, gate_app_id=gate_app_id,
            fix_branch_protection=fix_branch_protection and not placeholder_repo_target,
            fix_branch_protection_dry_run=fix_branch_protection_dry_run and not placeholder_repo_target,
            branch_protection_stage=branch_protection_stage, skip_legacy_automerge=not cross_repo,
            unknown_gate_publisher=(cross_repo or not wf_safe or not is_checkout_root),
        ))
        if fix_branch_protection and placeholder_repo_target:
            checks.append(DoctorCheck(
                name="github.branch_protection", status=STATUS_FAIL,
                message="aborted --fix-branch-protection because target repository is a starter or placeholder slug",
                detail={"fix_aborted": True, "reason": "placeholder_repo_target"},
                remediation="Pass an explicit non-placeholder `--repo OWNER/REPO`, then rerun with `--fix-branch-protection`.",
            ))
    return DoctorReport(str(policy_path), str(provider_templates_path), profile, tuple(checks))
