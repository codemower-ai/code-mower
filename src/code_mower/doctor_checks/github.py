"""GitHub auth, repository, and Actions cost diagnostics facade."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Mapping, Sequence

from code_mower import audit_limits as code_mower_audit_limits
from code_mower import config as code_mower_config

from .adoption import detect_repo_slug
from .common import (
    ACTIONS_COST_SAMPLE_DEFAULT,
    DoctorCheck,
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_SKIP,
    STATUS_WARN,
)
from .audit_limits import check_recent_pr_diff_median
from .github_actions import (
    _check_actions_cost_sample,
    _check_recent_actions_billing_blocks,
)
from .github_actions_permissions import check_actions_permissions
from .github_actions_policies import check_pull_request_target_policy
from .github_api import _github_api_json
from .github_branch import (
    GITHUB_ACTIONS_APP_ID,
    check_branch_protection,
    validate_gate_app_id,
)
from .github_config import configured_repositories, selected_saas_or_hosted_lanes
from .github_human_token import (
    check_gate_automerge_token,
    check_human_automation_token,
    probe_github_app_secrets,
)
from .github_provider import check_private_repo_provider_surface
from .github_repo import (
    _reusable_caller_gate_publishers,
    check_commit_statuses_read,
    check_gate_dual_writer,
    check_repo_auto_merge,
    check_repo_metadata,
    check_repo_permissions,
)
from .github_trusted_authors import check_trusted_bot_authors_human_owner


def _resolve_git_toplevel(path: Path) -> Path:
    """Return the Git worktree root for ``path``, or ``path`` if not inside one."""

    try:
        completed = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return path
    if completed.returncode == 0:
        toplevel = completed.stdout.strip()
        if toplevel:
            candidate = Path(toplevel)
            if candidate.is_dir():
                return candidate
    return path


def _resolve_repo_checkout(
    repo: Mapping[str, Any],
    *,
    slug: str,
    repo_count: int,
    repo_root: Path | None,
    checkout_repo_slug: str,
    repo_source: str,
    fallback_checkout_root: Path | None = None,
    fallback_checkout_slug: str = "",
) -> Path | None:
    """Return the local checkout directory that belongs to ``slug``, or ``None``."""

    from_config = repo_source in {"", "config"}
    local_path_env = str(repo.get("local_path_env") or "").strip()
    if local_path_env:
        configured_path = os.environ.get(local_path_env, "").strip()
        if configured_path:
            candidate = Path(configured_path).expanduser()
            if candidate.is_dir():
                candidate_slug = detect_repo_slug(candidate)
                if candidate_slug:
                    if candidate_slug.casefold() == slug.casefold():
                        return _resolve_git_toplevel(candidate)
                elif from_config:
                    return _resolve_git_toplevel(candidate)

    if repo_root is not None:
        if checkout_repo_slug:
            if checkout_repo_slug.casefold() == slug.casefold():
                return _resolve_git_toplevel(repo_root)
        elif (
            from_config
            and repo_count == 1
            and (repo_root / "code-mower.yml").is_file()
        ):
            return _resolve_git_toplevel(repo_root)

    if (
        fallback_checkout_root is not None
        and fallback_checkout_slug
        and fallback_checkout_slug.casefold() == slug.casefold()
    ):
        return _resolve_git_toplevel(fallback_checkout_root)
    return None


def _resolve_effective_gate_publisher(gh_path: str, slug: str, config: Mapping[str, Any], repo_root: Path | None, http_timeout: int) -> str:
    if repo_root is None: return "__unresolved__"  # noqa: E701
    caller_pubs, has_standalone, has_legacy = _reusable_caller_gate_publishers(repo_root)
    if "__unresolved__" in caller_pubs or any(p and "${{" in p for p in caller_pubs): return "__unresolved__"  # noqa: E701
    try:
        fallback = None
        if not caller_pubs or None in caller_pubs:
            var_p, var_d = _github_api_json(gh_path, f"repos/{slug}/actions/variables/CODE_MOWER_GATE_PUBLISHER", http_timeout=http_timeout)
            if var_p is None and var_d.get("http_status") != 404: return "__unresolved__"  # noqa: E701
            fallback = code_mower_config.parse_gate_publisher(rv) if (rv := str(var_p.get("value") or "").strip() if isinstance(var_p, Mapping) else "") else code_mower_config.gate_publisher_from_config(config)
        resolved = {code_mower_config.parse_gate_publisher(p) if p is not None else fallback for p in caller_pubs}
        pub = "__unresolved__" if len(resolved) > 1 else (next(iter(resolved)) if resolved else str(fallback))
        return "__unresolved__" if (pub == "cloud_app" and (has_standalone or has_legacy)) or (pub == "actions" and not (caller_pubs or has_standalone or has_legacy)) else pub
    except ValueError: return "__unresolved__"  # noqa: E701


def _resolve_gate_app_id(
    config: Mapping[str, Any],
    explicit_gate_app_id: int | None,
) -> tuple[int | None, str | None]:
    if explicit_gate_app_id is not None:
        return validate_gate_app_id(explicit_gate_app_id, label="gate_app_id")
    surface = config.get("owner_surface")
    if isinstance(surface, Mapping) and surface.get("gate_app_id") is not None:
        return validate_gate_app_id(
            surface["gate_app_id"],
            label="owner_surface.gate_app_id",
            allow_numeric_string=True,
        )
    return None, None


def check_github_setup(
    *,
    config: Mapping[str, Any],
    lanes: Sequence[tuple[str, Mapping[str, Any]]],
    http_timeout: int,
    actions_cost_sample: int = ACTIONS_COST_SAMPLE_DEFAULT,
    adoption: bool = False,
    adoption_posture: str = "reviewer-gate",
    pilot_mode: str = "manual",
    shareable: bool = False,
    repo_root: Path | None = None,
    repo_source: str = "",
    checkout_repo_slug: str | None = None,
    fallback_checkout_root: Path | None = None,
    gate_app_id: int | None = None,
    fix_branch_protection: bool = False,
    fix_branch_protection_dry_run: bool = False,
    branch_protection_stage: str | None = None,
    skip_legacy_automerge: bool = False,
    unknown_gate_publisher: bool = False,
) -> list[DoctorCheck]:
    checks: list[DoctorCheck] = []
    gh_path = shutil.which("gh")
    if not gh_path:
        missing_cli = [
            DoctorCheck(
                name="github.cli",
                status=STATUS_FAIL if fix_branch_protection else STATUS_WARN,
                message="GitHub setup checks require the gh CLI",
                detail={"gh_path": "", **({"fix_aborted": True} if fix_branch_protection else {})},
                remediation=(
                    "Install GitHub CLI, run `gh auth login`, then rerun "
                    "`code-mower doctor --github`."
                ),
            )
        ]
        return missing_cli

    checks.append(
        DoctorCheck(
            name="github.cli",
            status=STATUS_PASS,
            message="gh found for GitHub setup checks",
            detail=(
                {"command": "gh", "available": True}
                if shareable
                else {"gh_path": gh_path}
            ),
        )
    )

    resolved_checkout_slug = checkout_repo_slug
    if resolved_checkout_slug is None:
        resolved_checkout_slug = detect_repo_slug(repo_root) if repo_root is not None else ""
    resolved_fallback_slug = (
        detect_repo_slug(fallback_checkout_root)
        if fallback_checkout_root is not None and fallback_checkout_root != repo_root else ""
    )
    repos = list(configured_repositories(config))
    if not repos and fix_branch_protection:
        inferred_slug = (resolved_checkout_slug or resolved_fallback_slug).strip()
        if inferred_slug and inferred_slug.casefold() != "owner/example" and "todo_" not in inferred_slug.casefold():
            repos = [{"slug": inferred_slug, "default_branch": "main"}]
            repo_source = repo_source or "git_remote"
    if not repos:
        checks.append(
            DoctorCheck(
                name="github.repositories",
                status=STATUS_FAIL if fix_branch_protection else STATUS_WARN,
                message="config declares no repositories for GitHub setup checks",
                detail={"fix_aborted": True, "reason": "repo_slug_unresolved"} if fix_branch_protection else None,
                remediation=(
                    "Pass `--repo OWNER/REPO`, set the Git `origin` remote, or configure `repositories[].slug`."
                    if fix_branch_protection else "Add repositories[].slug entries to code-mower.yml before "
                    "running GitHub-backed audits."
                ),
            )
        )
        return checks

    selected_saas_or_hosted = selected_saas_or_hosted_lanes(lanes)
    has_merge_authority = any(bool(lane.get("merge_authority")) for _lane_id, lane in lanes)
    audit_limit_settings = code_mower_audit_limits.audit_limits_from_config(config)
    private_repos: list[str] = []
    unknown_visibility_repos: list[str] = []
    for repo in repos:
        slug = str(repo.get("slug") or "")
        metadata_check, metadata = check_repo_metadata(
            gh_path=gh_path,
            slug=slug,
            configured_default_branch=str(repo.get("default_branch") or "main"),
            http_timeout=http_timeout,
        )
        checks.append(metadata_check)
        if metadata is None:
            unknown_visibility_repos.append(slug)
            if fix_branch_protection:
                checks.append(
                    DoctorCheck(
                        name="github.branch_protection",
                        status=STATUS_FAIL,
                        message=f"{slug} aborted branch protection repair: repository metadata unavailable",
                        detail={"repo": slug, "fix_aborted": True},
                        remediation="Verify `gh auth` can read repository metadata, then rerun with `--fix-branch-protection`.",
                    )
                )
            continue

        if metadata.is_private:
            private_repos.append(slug)

        target_repo_root = _resolve_repo_checkout(
            repo,
            slug=slug,
            repo_count=len(repos),
            repo_root=repo_root,
            checkout_repo_slug=resolved_checkout_slug,
            repo_source=repo_source,
            fallback_checkout_root=fallback_checkout_root,
            fallback_checkout_slug=resolved_fallback_slug,
        )
        effective_gate_app_id, gate_app_id_error = _resolve_gate_app_id(config, gate_app_id)
        try:
            parsed_bp = code_mower_config.branch_protection_from_config(config)
            bp_config, bp_config_error = (parsed_bp if parsed_bp.enabled else code_mower_config.BranchProtectionConfig()), None
        except ValueError as exc:
            bp_config, bp_config_error = code_mower_config.BranchProtectionConfig(), str(exc)
        effective_bp_stage = branch_protection_stage if branch_protection_stage is not None else bp_config.require_gate
        try:
            configured_publisher = None if unknown_gate_publisher else code_mower_config.gate_publisher_from_config(config)
        except ValueError:
            configured_publisher = None
        resolve_pub = unknown_gate_publisher or (fix_branch_protection and effective_bp_stage == "auto") or skip_legacy_automerge or configured_publisher == "cloud_app"
        gate_publisher = "__unresolved__" if unknown_gate_publisher else (_resolve_effective_gate_publisher(gh_path, slug, config, target_repo_root, http_timeout) if resolve_pub else None)
        app_secrets = probe_github_app_secrets(gh_path=gh_path, slug=slug, http_timeout=http_timeout)
        github_app_secrets_present = bool(app_secrets.get("configured"))
        effective_publisher = gate_publisher if gate_publisher is not None else configured_publisher
        github_app_configured = effective_gate_app_id is not None or effective_publisher == "cloud_app"
        branch_protection_check = (
            DoctorCheck(
                name="github.branch_protection",
                status="fail",
                message=f"{slug}@{metadata.default_branch} aborted branch protection check: {gate_app_id_error or bp_config_error}",
                detail={
                    "repo": slug,
                    "default_branch": metadata.default_branch,
                    **({"invalid_gate_app_id": True} if gate_app_id_error is not None else {"invalid_branch_protection_config": True}),
                    "fix_aborted": bool(fix_branch_protection),
                },
                remediation=(
                    f"Set `owner_surface.gate_app_id` to a positive GitHub App ID other than "
                    f"{GITHUB_ACTIONS_APP_ID}, or remove it to allow Any source."
                    if gate_app_id_error is not None
                    else "Fix the `branch_protection` block in `code-mower.yml` and rerun."
                ),
            )
            if (gate_app_id_error is not None or bp_config_error is not None)
            else check_branch_protection(
                gh_path=gh_path,
                slug=slug,
                default_branch=metadata.default_branch,
                http_timeout=http_timeout,
                required_status_context=(
                    "code-mower/gate"
                    if (has_merge_authority or fix_branch_protection or effective_gate_app_id is not None or (bp_config.enabled and bp_config.require_gate != "ci"))
                    else None
                ),
                adoption=adoption,
                github_app_configured=github_app_configured,
                github_app_secrets_present=github_app_secrets_present,
                gate_app_id=effective_gate_app_id,
                fix_branch_protection=fix_branch_protection,
                dry_run=fix_branch_protection_dry_run,
                branch_protection_stage=effective_bp_stage,
                branch_protection_config=bp_config,
                gate_publisher=gate_publisher,
                repo_root=target_repo_root,
            )
        )
        cost_publisher = effective_publisher if effective_publisher in code_mower_config.ALLOWED_GATE_PUBLISHERS else None
        checks.extend(
            [
                check_repo_permissions(slug=slug, repo_payload=metadata.payload),
                check_commit_statuses_read(gh_path=gh_path, slug=slug, default_branch=metadata.default_branch, http_timeout=http_timeout),
                check_actions_permissions(
                    gh_path=gh_path,
                    slug=slug,
                    http_timeout=http_timeout,
                ),
                check_pull_request_target_policy(
                    gh_path=gh_path,
                    slug=slug,
                    is_private=metadata.is_private,
                    repo_root=target_repo_root,
                    http_timeout=http_timeout,
                    adoption=adoption,
                    adoption_posture=adoption_posture,
                ),
                _check_recent_actions_billing_blocks(
                    gh_path=gh_path,
                    slug=slug,
                    http_timeout=http_timeout,
                ),
                _check_actions_cost_sample(
                    gh_path=gh_path,
                    slug=slug,
                    private=metadata.is_private,
                    http_timeout=http_timeout,
                    sample_limit=actions_cost_sample,
                    repo_root=target_repo_root,
                    gate_publisher=cost_publisher,
                ),
                branch_protection_check,
                check_recent_pr_diff_median(
                    gh_path=gh_path,
                    slug=slug,
                    hard_limit_bytes=audit_limit_settings.max_diff_hard_limit_bytes,
                    http_timeout=http_timeout,
                ),
                check_trusted_bot_authors_human_owner(gh_path=gh_path, slug=slug, repo_payload=metadata.payload, config=config, http_timeout=http_timeout),
            ]
        )
        if adoption:
            checks.append(check_gate_dual_writer(gh_path=gh_path, slug=slug, default_branch=metadata.default_branch, config=config, http_timeout=http_timeout, repo_root=target_repo_root, unknown_gate_publisher=unknown_gate_publisher))
        token_config = {k: v for k, v in config.items() if k != "builder_identity"} if (skip_legacy_automerge and effective_publisher == "cloud_app") else config
        checks.append(
            check_human_automation_token(
                gh_path=gh_path,
                slug=slug,
                config=token_config,
                lanes=lanes,
                http_timeout=http_timeout,
                adoption=adoption,
                adoption_posture=adoption_posture,
                github_app_secrets_present=github_app_secrets_present,
            )
        )
        if has_merge_authority and skip_legacy_automerge and effective_publisher == "cloud_app":
            checks.extend(DoctorCheck(name, STATUS_SKIP, "Cloud Gate GitHub App manages merge posture directly; legacy Actions auto-merge settings are not required", detail={"repo": slug, "gate_publisher": "cloud_app"}) for name in ("github.repo.auto_merge", "github.gate_automerge_token"))
        elif has_merge_authority and (skip_legacy_automerge or unknown_gate_publisher) and effective_publisher == "__unresolved__":
            checks.extend(DoctorCheck(name, STATUS_WARN, f"could not verify effective gate publisher for {slug}; skipping legacy Actions auto-merge checks", detail={"repo": slug, "gate_publisher": "unresolved"}, remediation="Rerun from a verified repository checkout with `CODE_MOWER_GATE_PUBLISHER` readable to confirm whether legacy Actions auto-merge checks apply.") for name in ("github.repo.auto_merge", "github.gate_automerge_token"))
        elif has_merge_authority:
            checks.append(
                check_repo_auto_merge(
                    slug=slug,
                    repo_payload=metadata.payload,
                    adoption=adoption,
                    adoption_posture=adoption_posture,
                )
            )
            checks.append(
                check_gate_automerge_token(
                    gh_path=gh_path,
                    slug=slug,
                    config=config,
                    http_timeout=http_timeout,
                    promoted=pilot_mode == "promoted",
                )
            )

    provider_check = check_private_repo_provider_surface(
        private_repos=private_repos,
        unknown_visibility_repos=unknown_visibility_repos,
        selected_saas_or_hosted=selected_saas_or_hosted,
    )
    if provider_check is not None:
        checks.append(provider_check)

    return checks
