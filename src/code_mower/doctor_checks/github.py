"""GitHub auth, repository, and Actions cost diagnostics facade."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Mapping, Sequence

from code_mower import audit_limits as code_mower_audit_limits

from .adoption import detect_repo_slug
from .common import (
    ACTIONS_COST_SAMPLE_DEFAULT,
    DoctorCheck,
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_WARN,
)
from .audit_limits import check_recent_pr_diff_median
from .github_actions import (
    _check_actions_cost_sample,
    _check_recent_actions_billing_blocks,
)
from .github_actions_permissions import check_actions_permissions
from .github_actions_policies import check_pull_request_target_policy
from .github_branch import GITHUB_ACTIONS_APP_ID, check_branch_protection
from .github_config import configured_repositories, selected_saas_or_hosted_lanes
from .github_human_token import (
    check_gate_automerge_token,
    check_human_automation_token,
    probe_github_app_secrets,
)
from .github_provider import check_private_repo_provider_surface
from .github_repo import (
    check_commit_statuses_read,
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


def _resolve_gate_app_id(
    config: Mapping[str, Any],
    explicit_gate_app_id: int | None,
) -> tuple[int | None, str | None]:
    if explicit_gate_app_id is not None:
        if (
            isinstance(explicit_gate_app_id, bool)
            or not isinstance(explicit_gate_app_id, int)
            or explicit_gate_app_id <= 0
            or explicit_gate_app_id == GITHUB_ACTIONS_APP_ID
        ):
            return (
                None,
                f"invalid gate_app_id {explicit_gate_app_id!r}; must be a positive GitHub App ID other than {GITHUB_ACTIONS_APP_ID} (GitHub Actions)",
            )
        return explicit_gate_app_id, None
    surface = config.get("owner_surface")
    if isinstance(surface, Mapping) and surface.get("gate_app_id") is not None:
        raw = surface["gate_app_id"]
        if isinstance(raw, bool):
            return None, f"invalid owner_surface.gate_app_id {raw!r}; must be a positive GitHub App ID integer"
        if isinstance(raw, int):
            parsed = raw
        elif isinstance(raw, str) and re.fullmatch(r"[+-]?\d+", raw.strip()):
            parsed = int(raw.strip())
        else:
            return None, f"invalid owner_surface.gate_app_id {raw!r}; must be a positive GitHub App ID integer"
        if parsed <= 0 or parsed == GITHUB_ACTIONS_APP_ID:
            return (
                None,
                f"invalid owner_surface.gate_app_id {parsed}; must be a positive GitHub App ID other than {GITHUB_ACTIONS_APP_ID} (GitHub Actions)",
            )
        return parsed, None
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

    repos = configured_repositories(config)
    if not repos:
        checks.append(
            DoctorCheck(
                name="github.repositories",
                status=STATUS_FAIL if fix_branch_protection else STATUS_WARN,
                message="config declares no repositories for GitHub setup checks",
                detail={"fix_aborted": True} if fix_branch_protection else None,
                remediation=(
                    "Add repositories[].slug entries to code-mower.yml before "
                    "running GitHub-backed audits."
                ),
            )
        )
        return checks

    selected_saas_or_hosted = selected_saas_or_hosted_lanes(lanes)
    has_merge_authority = any(bool(lane.get("merge_authority")) for _lane_id, lane in lanes)
    audit_limit_settings = code_mower_audit_limits.audit_limits_from_config(config)
    resolved_checkout_slug = (
        checkout_repo_slug
        if checkout_repo_slug is not None
        else (detect_repo_slug(repo_root) if repo_root is not None else "")
    )
    resolved_fallback_slug = (
        detect_repo_slug(fallback_checkout_root)
        if (
            fallback_checkout_root is not None
            and fallback_checkout_root != repo_root
        )
        else ""
    )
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
        app_secrets = probe_github_app_secrets(gh_path=gh_path, slug=slug, http_timeout=http_timeout)
        github_app_configured = bool(app_secrets.get("configured")) or effective_gate_app_id is not None
        branch_protection_check = (
            DoctorCheck(
                name="github.branch_protection",
                status="fail",
                message=f"{slug}@{metadata.default_branch} aborted branch protection check: {gate_app_id_error}",
                detail={
                    "repo": slug,
                    "default_branch": metadata.default_branch,
                    "invalid_gate_app_id": True,
                    "fix_aborted": bool(fix_branch_protection),
                },
                remediation=(
                    f"Set `owner_surface.gate_app_id` to a positive GitHub App ID other than "
                    f"{GITHUB_ACTIONS_APP_ID}, or remove it to allow Any source."
                ),
            )
            if gate_app_id_error is not None
            else check_branch_protection(
                gh_path=gh_path,
                slug=slug,
                default_branch=metadata.default_branch,
                http_timeout=http_timeout,
                required_status_context=(
                    "code-mower/gate"
                    if (has_merge_authority or fix_branch_protection or effective_gate_app_id is not None)
                    else None
                ),
                adoption=adoption,
                github_app_configured=github_app_configured,
                gate_app_id=effective_gate_app_id,
                fix_branch_protection=fix_branch_protection,
                dry_run=fix_branch_protection_dry_run,
            )
        )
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
        checks.append(
            check_human_automation_token(
                gh_path=gh_path,
                slug=slug,
                config=config,
                lanes=lanes,
                http_timeout=http_timeout,
                adoption=adoption,
                adoption_posture=adoption_posture,
                github_app_secrets_present=bool(app_secrets.get("configured")),
                repo_root=target_repo_root,
            )
        )
        if has_merge_authority:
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
                    github_app_secrets_present=bool(app_secrets.get("configured")),
                    repo_root=target_repo_root,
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
