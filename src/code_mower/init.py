#!/usr/bin/env python3
"""Initialize Code Mower (v2 .code-mower/policy.yml by default; --legacy-v1 for v1 workflows)."""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from code_mower import agent_rules as code_mower_agent_rules
from code_mower import branch_policy
from code_mower import package as code_mower_package
from code_mower import participants as code_mower_participants
from code_mower.package_rendering import _render_provider_catalog

if __package__ in {None, "", "tools"}:
    from tools import audit_limits as code_mower_audit_limits
    from tools import decisions as code_mower_decisions
    from tools import code_mower_secrets
    from tools.code_mower_config import (
        ConfigError,
        DEFAULT_FIX_ROUND_MENTIONS,
        RenderedPlan,
        _format_issues,
        _labels_for,
        load_config,
        required_secret_entries_for_lane,
        validate_config,
    )
    from tools.doctor_checks.github_human_token import human_automation_token_required
    from tools.workflow_actionlint import (
        GeneratedWorkflow,
        WorkflowLintError,
        WorkflowLintUnavailable,
        custom_self_hosted_runner_labels,
        is_github_workflow_path,
        run_actionlint_on_workflows,
    )
else:  # pragma: no cover - exercised after package extraction.
    from . import audit_limits as code_mower_audit_limits
    from . import decisions as code_mower_decisions
    from . import secrets as code_mower_secrets
    from .config import (
        ConfigError,
        DEFAULT_FIX_ROUND_MENTIONS,
        RenderedPlan,
        _format_issues,
        _labels_for,
        load_config,
        required_secret_entries_for_lane,
        validate_config,
    )
    from .doctor_checks.github_human_token import human_automation_token_required
    from .workflow_actionlint import (
        GeneratedWorkflow,
        WorkflowLintError,
        WorkflowLintUnavailable,
        custom_self_hosted_runner_labels,
        is_github_workflow_path,
        run_actionlint_on_workflows,
    )


WORKFLOW_TARGETS_BY_DRIVER = {
    "api_model": (
        ".github/workflows/{lane_stem}.yml",
        ".github/workflows/{lane_stem}-labeler.yml",
    ),
    "hosted_bridge": (
        ".github/workflows/{lane_stem}-bridge.yml",
        ".github/workflows/{lane_stem}-labeler.yml",
    ),
    "local_cli": (".github/workflows/{lane_stem}-labeler.yml",),
    "manual": (),
    "saas_event": (".github/workflows/{lane_stem}-labeler.yml",),
}

LOCAL_AUDIT_WORKFLOW_PATH = ".github/workflows/local-cli-audit.yml"
AUDIT_PUBLICATION_WORKFLOW_PATH = ".github/workflows/local-audit-publication.yml"

ATTESTED_LOCAL_AUDIT_LANES = frozenset({"claude", "codex", "antigravity_cli"})

def _lane_uses_attested_publication(lane: str, lane_cfg: Mapping[str, Any] | None = None) -> bool:
    if lane in {"claude", "codex"}:
        return True
    return lane in ATTESTED_LOCAL_AUDIT_LANES and isinstance(lane_cfg, Mapping) and bool(lane_cfg.get("merge_authority")) and not bool(lane_cfg.get("informational"))

def _audit_workflow_paths(lane, lane_cfg=None):
    paths = LOCAL_AUDIT_WORKFLOW_PATH
    if _lane_uses_attested_publication(lane, lane_cfg):
        paths += "," + AUDIT_PUBLICATION_WORKFLOW_PATH
    return paths

LOCAL_AUDIT_WORKFLOW_SOURCE = "self-hosted-local-audit-workflow-template"
LOCAL_AUDIT_WORKFLOW_TEMPLATE = "templates/workflows/self-hosted-local-audit.yml.j2"
LOCAL_AUDIT_RUNNER_LABEL = "code-mower-audit"
LOCAL_AUDIT_WRAPPERS = {
    "antigravity_cli": "tools/run_antigravity_audit_pr.sh",
    "claude": "tools/run_claude_audit_pr.sh",
    "codex": "tools/run_codex_audit_pr.sh",
    "devin_cli": "tools/run_devin_cli_audit_pr.sh",
}
GATE_HEALTH_WORKFLOW_PATH = ".github/workflows/code-mower-gate-health.yml"
GATE_HEALTH_WORKFLOW_TEMPLATE = "templates/workflows/code-mower-gate-health.yml.j2"
AGENT_PR_LABELER_WORKFLOW_PATH = ".github/workflows/code-mower-agent-pr-labeler.yml"
AGENT_PR_LABELER_WORKFLOW_TEMPLATE = "templates/workflows/code-mower-agent-pr-labeler.yml.j2"
FIX_ROUND_DISPATCH_WORKFLOW_PATH = ".github/workflows/code-mower-fix-round-dispatch.yml"
FIX_ROUND_DISPATCH_WORKFLOW_TEMPLATE = "templates/workflows/code-mower-fix-round-dispatch.yml.j2"
BUILDER_DISPATCH_WORKFLOW_PATH = ".github/workflows/dispatch-lanes.yml"
BUILDER_DISPATCH_WORKFLOW_TEMPLATE = "templates/workflows/dispatch-lanes.yml.j2"
LANE_MAC_RUNNER_WORKFLOW_PATH = ".github/workflows/lane-mac-runner.yml"
LANE_MAC_RUNNER_WORKFLOW_TEMPLATE = "templates/workflows/lane-mac-runner.yml.j2"
LANE_MAC_RUNNER_SCRIPT_PATH = "tools/lanes/run_mac_lane.sh"
LANE_MAC_RUNNER_SCRIPT_TEMPLATE = "templates/lanes/run_mac_lane.sh"
LANE_STANDING_README_PATH = "docs/lanes/README.md"
LANE_STANDING_README_TEMPLATE = "templates/lanes/README.md"
BUILDER_LANE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
BUILDER_ALIAS_TO_LANE = {
    "cursor": "cursor",
    "devin-cli": "devin",
    "devin-cloud": "devin",
    "grok": "cursor",
    "grok-bot": "cursor",
    "grok-build": "cursor",
}
BUILDER_LEGACY_BUILDER_LABELS = {
    "cursor": ("builder:grok-bot", "builder:grok-build"),
}
BUILDER_LEGACY_DISPATCH_LABELS = {
    "cursor": ("dispatched:grok-bot",),
}
BUILDER_DEFAULT_MENTIONS = {
    "claude": "Claude lane -",
    "codex": "@codex",
    **DEFAULT_FIX_ROUND_MENTIONS,
}
BUILDER_DEFAULT_DOC_SLUGS = {
    "claude": "claude",
    "codex": "codex",
    "cursor": "cursor",
    "devin": "devin",
}
MAC_RUNNER_BUILDER_LANES = {"claude", "codex", "devin"}

DEFAULT_APPLY_OUTPUT_DIR = ".code-mower.generated"
APPLY_MANIFEST_FILENAME = "code-mower-init-plan.json"
APPLY_SUMMARY_FILES = (
    "labels.txt",
    "required-secrets.txt",
    "required-variables.txt",
    "smoke-tests.sh",
)
ADOPTION_CONFIG_PATH = "code-mower.yml"
ADOPTION_CONFIG_FIELDS = (
    "repositories[0].slug",
    "repositories[0].default_branch",
    "owner_surface.owner_login",
    "owner_surface.status_issue",
    "decisions.authorities",
)
OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
REFERENCE_PYTHON = ".code-mower-venv/bin/python"
GEMINI_AUTH_FILE_ENV = "GEMINI_API_KEY_FILE"
GEMINI_AUTH_ENV_NAMES = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
STARTER_DATA_FILES = (
    (
        "calibration-corpus.json",
        "tools/calibration_corpus.example.json",
        "templates/calibration-corpus.example.json",
        "starter-calibration-corpus",
    ),
    (
        "context-packs.json",
        "tools/context_packs.example.json",
        "templates/context-packs.example.json",
        "starter-context-packs",
    ),
    (
        "reviewer-spend.json",
        "tools/reviewer_spend.example.json",
        "templates/reviewer-spend.example.json",
        "starter-reviewer-spend",
    ),
    (
        "reviewer-value-report.example.md",
        "tools/reviewer_value_report.example.md",
        "templates/reviewer-value-report.example.md",
        "starter-reviewer-value-report",
    ),
)

PRODUCT_SUPPORT_FILES = (
    ("tools/audit_publication.py", "audit_publication.py", "product-support-helper", "0644"),
    ("tools/trailer_comment_labeler.py", "trailer_comment_labeler.py", "product-support-helper", "0644"),
    ("tools/lane_configs/__init__.py", "lane_configs/__init__.py", "product-support-helper", "0644"),
    (
        "tools/builder_lineage.py",
        "builder_lineage.py",
        "product-support-helper",
        "0644",
    ),
    (
        "tools/code_mower",
        "templates/product-support/code_mower",
        "product-support-wrapper",
        "0755",
    ),
    (
        "tools/code_mower_standalone_shadow.sh",
        "templates/product-support/code_mower_standalone_shadow.sh",
        "product-support-wrapper",
        "0755",
    ),
    (
        "tools/code_mower_standalone_pin.env",
        "templates/product-support/code_mower_standalone_pin.env",
        "product-support-config",
        "0644",
    ),
    (
        "tools/run_codex_audit_pr.sh",
        "templates/product-support/run_codex_audit_pr.sh",
        "product-support-wrapper",
        "0755",
    ),
    (
        "tools/run_claude_audit_pr.sh",
        "templates/product-support/run_claude_audit_pr.sh",
        "product-support-wrapper",
        "0755",
    ),
    (
        "tools/run_antigravity_audit_pr.sh",
        "templates/product-support/run_antigravity_audit_pr.sh",
        "product-support-wrapper",
        "0755",
    ),
    (
        "tools/run_devin_cli_audit_pr.sh",
        "templates/product-support/run_devin_cli_audit_pr.sh",
        "product-support-wrapper",
        "0755",
    ),
    (
        # Copy the packaged helper module so product-repo gate workflows can
        # import tools.audit_labeler_lib without a separate package install.
        "tools/audit_labeler_lib.py",
        "audit_labeler_lib.py",
        "product-support-helper",
        "0644",
    ),
    (
        "tools/context_review.py",
        "context_review.py",
        "product-support-helper",
        "0644",
    ),
    (
        "tools/yaml_subset.py",
        "yaml_subset.py",
        "product-support-helper",
        "0644",
    ),
    ("tools/file_locks.py", "file_locks.py", "product-support-helper", "0644"),
    (
        "tools/safe_gh_comment.py",
        "templates/product-support/safe_gh_comment.py",
        "product-support-helper",
        "0755",
    ),
    (
        "tools/status_report.py",
        "templates/product-support/status_report.py",
        "product-support-status-report",
        "0755",
    ),
)

# Retired consumer-repo vendored helpers: resolved from the installed
# `code_mower` package instead of copied into `tools/` (Ref #1160).
RETIRED_PRODUCT_SUPPORT_FILES: tuple[tuple[str, str], ...] = (
    ("tools/decisions.py", "decisions.py"),
    ("tools/p2_cap.py", "p2_cap.py"),
    ("tools/p2_graduation.py", "p2_graduation.py"),
    ("tools/p2_gate_bridge.py", "p2_gate_bridge.py"),
)

OWNER_SURFACE_DEFAULTS = {
    "owner_login": "TODO_OWNER_LOGIN",
    "needs_owner_label": "needs-owner",
    "owner_decision_label": "owner-decision",
    "owner_sitting_label": "owner-sitting",
    "gate_override_label": "gate:override",
    "auto_merge_label": "code-mower:auto-merge",
    "status_issue": "TODO_STATUS_ISSUE",
    "weekly_cron": "0 14 * * 1",
    "gate_health_cron": "7 * * * *",
    "gate_health_max_wait_minutes": "30",
    "gate_health_liveness_minutes": "45",
    "local_audit_runner_label": LOCAL_AUDIT_RUNNER_LABEL,
    "local_audit_runner_labels": "",
    "local_audit_runner_enabled_var": "CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED",
    "lane_runner_labels": "self-hosted,macOS,code-mower-lane",
    "lane_runner_enabled_var": "LANE_MAC_RUNNER_ENABLED",
    "lane_runner_cron": "*/15 * * * *",
    "lane_runner_max_minutes": "90",
    "lane_runner_trusted_authors": "",
    "builder_dispatch_cron": "*/30 * * * *",
    "builder_wip_cap": "5",
    "ready_label": "tier:R",
    "phase_labels": "phase:0,phase:1,phase:2,phase:3,phase:4,phase:5",
    "reviewer_spend_path": ".code-mower/reviewer-spend.json",
    "reviewer_value_report_path": ".code-mower/reviewer-value-report.md",
    "dispatch_token_env": "DISPATCH_TOKEN",
    "dispatch_token_expires_var": "DISPATCH_TOKEN_EXPIRES_AT",
}
LANE_MAC_RUNNER_TIMEOUT_GRACE_MINUTES = 15

HUMAN_AUTOMATION_TOKEN_SCOPES = (
    "Contents: read",
    "Issues: read/write",
    "Pull requests: read/write",
)

OWNER_SURFACE_WORKFLOW_FILES = (
    (
        ".github/workflows/needs-owner-notify.yml",
        "templates/workflows/needs-owner-notify.yml.j2",
        "owner-notify-workflow-template",
    ),
    (
        ".github/workflows/weekly-status.yml",
        "templates/workflows/weekly-status.yml.j2",
        "weekly-status-workflow-template",
    ),
)

AGENT_RULES_PATH = code_mower_agent_rules.AGENT_RULES_PATH
GATE_WORKFLOW_PATH = ".github/workflows/code-mower-gate.yml"
GATE_WORKFLOW_TEMPLATE = "templates/workflows/code-mower-gate.yml.j2"
THIN_PROFILE_ID = "thin"
THIN_WORKFLOW_PATH = code_mower_agent_rules.THIN_WORKFLOW_RELPATH
THIN_WORKFLOW_TEMPLATE = "templates/workflows/code-mower-thin.yml.j2"
DEFAULT_OWNER_LABEL = "needs-owner"
LEGACY_V1_DEPRECATION_WARNING = (
    "warning: legacy v1 multi-workflow scaffolding (--legacy-v1, root code-mower.yml, "
    "and legacy init options) is deprecated in v2.2.0; migrate to v2 .code-mower/policy.yml "
    "with `code-mower init --v2 --apply`, then preview workflow removal with "
    "`code-mower upgrade --to-zero-workflow` before applying with `--apply` "
    "(see docs/v2-zero-workflow-onboarding.md)."
)


@dataclass(frozen=True)
class InitProfile:
    profile_id: str
    description: str
    lanes: tuple[str, ...]


@dataclass(frozen=True)
class MaterializedGeneratedFile:
    entry: Mapping[str, Any]
    path: str
    destination: Path
    text: str
    placeholder: bool


def _profile(config: Mapping[str, Any], profile_id: str) -> InitProfile:
    profiles = config.get("profiles")
    if not isinstance(profiles, Mapping) or profile_id not in profiles:
        available = ", ".join(sorted(profiles)) if isinstance(profiles, Mapping) else "none"
        raise ConfigError(f"unknown profile {profile_id!r}; available profiles: {available}")
    profile = profiles[profile_id]
    if not isinstance(profile, Mapping):
        raise ConfigError(f"profile {profile_id!r} must be a mapping")
    lanes = profile.get("lanes", [])
    if not isinstance(lanes, list):
        raise ConfigError(f"profile {profile_id!r} lanes must be a list")
    return InitProfile(
        profile_id=profile_id,
        description=str(profile.get("description", "")),
        lanes=tuple(str(lane) for lane in lanes),
    )


def _workflow_targets(lane_id: str, lane: Mapping[str, Any]) -> tuple[str, ...]:
    templates = WORKFLOW_TARGETS_BY_DRIVER.get(str(lane.get("driver")), ())
    normalized = lane_id.replace("_", "-")
    lane_type = str(lane.get("type"))
    suffix = "-review" if lane_type == "review" else "-audit"
    lane_stem = normalized if normalized.endswith(suffix) else f"{normalized}{suffix}"
    return tuple(template.format(lane_stem=lane_stem) for template in templates)


def _trailer_lane_name(lane_id: str, lane: Mapping[str, Any]) -> str:
    return str(lane.get("trailer_lane") or lane.get("lane_config") or lane_id)


def _author_lane_name(lane_id: str, lane: Mapping[str, Any]) -> str:
    if explicit := lane.get("author_lane"):
        return str(explicit)
    trailer = _trailer_lane_name(lane_id, lane)
    return "antigravity" if trailer == "antigravity_cli" else trailer


def _lane_module_name(lane_id: str) -> str:
    return lane_id.replace("-", "_")


def _display_name(raw_name: str) -> str:
    return raw_name.replace("_", " ").replace("-", " ").title()


def _workflow_name_for_target(target: str) -> str:
    stem = Path(target).stem.replace("-", " ")
    return stem[:1].upper() + stem[1:]


def _normalize_repo_slug(value: str, *, option: str = "--add-repo") -> str:
    slug = value.strip().strip("/")
    if not OWNER_REPO_RE.fullmatch(slug):
        raise ConfigError(f"{option} expects an OWNER/REPO slug")
    return slug


def _github_repo_slug_from_remote(remote_url: str) -> str:
    remote = remote_url.strip()
    if remote.startswith("git@github.com:"):
        remote = remote.removeprefix("git@github.com:")
    elif remote.startswith("https://github.com/"):
        remote = remote.removeprefix("https://github.com/")
    elif remote.startswith("http://github.com/"):
        remote = remote.removeprefix("http://github.com/")
    elif remote.startswith("ssh://git@github.com/"):
        remote = remote.removeprefix("ssh://git@github.com/")
    else:
        return ""
    slug = remote.removesuffix(".git").strip("/")
    return slug if OWNER_REPO_RE.fullmatch(slug) else ""


def _detect_github_repo_slug(repo_path: Path, *, git_bin: str = "git") -> str:
    try:
        completed = subprocess.run(
            [git_bin, "-C", str(repo_path), "config", "--get", "remote.origin.url"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError:
        return ""
    if completed.returncode != 0:
        return ""
    return _github_repo_slug_from_remote(completed.stdout)


def _target_repo_slug_for_labels(
    checkout_dir: Path,
    *,
    explicit_repo: str | None = None,
) -> str:
    if explicit_repo:
        return _normalize_repo_slug(explicit_repo, option="--repo")
    return _detect_github_repo_slug(checkout_dir)


def config_with_added_repositories(
    config: Mapping[str, Any],
    add_repos: list[str] | tuple[str, ...],
) -> tuple[Mapping[str, Any], tuple[str, ...]]:
    """Return a config copy with additional repository targets appended."""

    if not add_repos:
        return config, ()
    repositories = list(config.get("repositories") or [])
    existing_slugs = {
        str(repo.get("slug") or "")
        for repo in repositories
        if isinstance(repo, Mapping)
    }
    added: list[str] = []
    for raw_slug in add_repos:
        slug = _normalize_repo_slug(raw_slug)
        if slug in existing_slugs:
            continue
        repositories.append({"slug": slug, "default_branch": "main"})
        existing_slugs.add(slug)
        added.append(slug)
    return {**dict(config), "repositories": repositories}, tuple(added)


def _repository_entries(config: Mapping[str, Any]) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for repo in config.get("repositories") or []:
        if not isinstance(repo, Mapping):
            continue
        slug = str(repo.get("slug") or "")
        if not slug:
            continue
        entry = {
            "slug": slug,
            "default_branch": str(repo.get("default_branch") or "main"),
        }
        local_path_env = str(repo.get("local_path_env") or "")
        if local_path_env:
            entry["local_path_env"] = local_path_env
        entries.append(entry)
    return entries


def _audit_token_env(lane: Mapping[str, Any]) -> str:
    token_env = lane.get("token_env", [])
    if not isinstance(token_env, list):
        token_env = []
    names = [str(name) for name in token_env]
    for name in names:
        if name != "GITHUB_TOKEN" and name.endswith("_LABEL_TOKEN"):
            return name
    for name in names:
        if name != "GITHUB_TOKEN":
            return name
    return "CODE_MOWER_AUDIT_LABEL_TOKEN"


def _token_env_names(lane: Mapping[str, Any]) -> tuple[str, ...]:
    token_env = lane.get("token_env", [])
    if isinstance(token_env, str):
        return (token_env,)
    if isinstance(token_env, list):
        return tuple(str(name) for name in token_env)
    return ()


def _bot_author_csv(authors: str, lane: Mapping[str, Any]) -> str:
    values = [author.strip() for author in authors.split(",") if author.strip()]
    return ",".join(dict.fromkeys(values))


def _authors_env_for_trailer_lane(trailer_lane: str) -> str:
    lane_config = _load_trailer_lane_config(trailer_lane)
    if lane_config is not None:
        return lane_config.authors_env_var
    normalized = trailer_lane.replace("-", "_").upper()
    explicit = {
        "CLAUDE": "CLAUDE_AUDIT_BOT_AUTHORS",
        "CODEX": "CODEX_BOT_AUTHORS",
        "DEVIN": "DEVIN_BOT_AUTHORS",
    }
    return explicit.get(normalized, f"{normalized}_BOT_AUTHORS")


def _authors_env_for_lane(lane_id: str, lane: Mapping[str, Any]) -> str:
    if lane.get("driver") == "saas_event":
        adapter = str(lane.get("adapter") or lane.get("provider") or lane_id)
        return f"{adapter.replace('-', '_').upper()}_BOT_AUTHORS"
    return _authors_env_for_trailer_lane(_trailer_lane_name(lane_id, lane))


def _load_trailer_lane_config(trailer_lane: str) -> Any | None:
    try:
        if __package__ in {None, "", "tools"}:
            from tools.lane_configs import load_lane_config
        else:  # pragma: no cover - package import path covered by CLI tests.
            from .lane_configs import load_lane_config

        return load_lane_config(trailer_lane)
    except (ImportError, ModuleNotFoundError, ValueError):
        return None


def _default_trailer_bot_authors(trailer_lane: str) -> str:
    lane_config = _load_trailer_lane_config(trailer_lane)
    if lane_config is not None:
        return ",".join(lane_config.default_authors)
    stem = trailer_lane.replace("_", "-")
    return f"{stem}-audit-bot,{stem}-audit-bot[bot]"


def _decision_coverage_for_trailer_lane(trailer_lane: str) -> bool:
    lane_config = _load_trailer_lane_config(trailer_lane)
    return bool(getattr(lane_config, "decision_coverage", False))


def _configured_bot_authors(lane: Mapping[str, Any]) -> str:
    provider_config = lane.get("provider_config")
    if not isinstance(provider_config, Mapping):
        return ""
    authors = provider_config.get("bot_authors", [])
    if not isinstance(authors, list):
        return ""
    return ",".join(str(author).strip() for author in authors if str(author).strip())


def _default_bot_authors_for_lane(lane_id: str, lane: Mapping[str, Any]) -> str:
    if lane.get("driver") == "saas_event":
        return _configured_bot_authors(lane)
    return _default_trailer_bot_authors(_trailer_lane_name(lane_id, lane))


def _trailer_prefix_for_lane(trailer_lane: str) -> str:
    return f"{trailer_lane.replace('-', '_').upper()}_AUDIT_STATE"


def _workflow_entry_for_target(
    lane_id: str,
    lane: Mapping[str, Any],
    target: str,
    *,
    author_exclusion_json: str = '{"enabled":false}',
    decision_authorities: str = "",
) -> dict[str, str]:
    driver = str(lane.get("driver"))
    labels = _labels_for(lane)
    trailer_lane = _trailer_lane_name(lane_id, lane)
    common = {
        "path": target,
        "lane_id": lane_id,
        "workflow_name": _workflow_name_for_target(target),
        "display_name": _display_name(trailer_lane),
        "needs_label": str(labels["needs"]),
        "done_label": str(labels["done"]),
        "blocked_label": str(labels["blocked"]),
        "label_token_env": _audit_token_env(lane),
        "author_exclusion_json": author_exclusion_json,
        "decision_authorities": decision_authorities,
    }
    if target.endswith("-bridge.yml"):
        return {
            **common,
            "source": "hosted-bridge-workflow-template",
            "copy_from": "templates/workflows/hosted-bridge.yml.j2",
            "package_copy_from": "templates/workflows/hosted-bridge.yml.j2",
        }
    if driver == "saas_event":
        adapter = str(lane.get("adapter") or lane.get("provider") or lane_id)
        return {
            **common,
            "source": "saas-reviewer-labeler-workflow-template",
            "copy_from": "templates/workflows/saas-reviewer-labeler.yml.j2",
            "package_copy_from": "templates/workflows/saas-reviewer-labeler.yml.j2",
            "adapter": adapter,
            "authors_env": f"{adapter.replace('-', '_').upper()}_BOT_AUTHORS",
            "bot_authors": _bot_author_csv(_configured_bot_authors(lane), lane),
        }
    return {
        **common,
        "source": "trailer-comment-labeler-workflow-template",
        "copy_from": "templates/workflows/trailer-comment-labeler.yml.j2",
        "package_copy_from": "templates/workflows/trailer-comment-labeler.yml.j2",
        "trailer_lane": trailer_lane,
        "trailer_prefix": _trailer_prefix_for_lane(trailer_lane),
        "authors_env": _authors_env_for_trailer_lane(trailer_lane),
        "bot_authors": _bot_author_csv(_default_trailer_bot_authors(trailer_lane), lane),
        "github_actions_workflows": _audit_workflow_paths(trailer_lane, lane) if driver == "local_cli" else "",
    }


def _trusted_author_variables_for_generated_files(
    generated_files: Sequence[Mapping[str, Any]],
) -> tuple[str, ...]:
    variables: list[str] = []
    for entry in generated_files:
        variable = str(entry.get("authors_env") or "").strip()
        if variable:
            variables.append(variable)
    return tuple(sorted(dict.fromkeys(variables)))


def _csv_value(value: Any, default: str) -> str:
    if isinstance(value, list):
        return ",".join(str(item).strip() for item in value if str(item).strip())
    if isinstance(value, str) and value.strip():
        return value.strip()
    return default


def _csv_items(value: Any, default: str = "") -> tuple[str, ...]:
    if isinstance(value, list):
        return tuple(str(item).strip() for item in value if str(item).strip())
    if isinstance(value, str):
        return tuple(item.strip() for item in value.split(",") if item.strip())
    return tuple(item.strip() for item in default.split(",") if item.strip())


_PLAIN_YAML_RUNNER_LABEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_YAML_NON_STRING_KEYWORDS = frozenset(
    {
        "true",
        "false",
        "yes",
        "no",
        "on",
        "off",
        "y",
        "n",
        "null",
        "nan",
        "inf",
    }
)
_BUILTIN_SELF_HOSTED_RUNNER_LABELS = frozenset(
    {"self-hosted", "linux", "windows", "macos", "x64", "arm", "arm64"}
)


def _lane_runner_label_items(value: Any) -> tuple[str, ...]:
    default = OWNER_SURFACE_DEFAULTS["lane_runner_labels"]
    return _csv_items(value, default) or _csv_items(default)


def _yaml_runner_label(label: str) -> str:
    """Emit an unquoted YAML scalar only when unambiguous in both YAML 1.1 and 1.2."""

    if (
        _PLAIN_YAML_RUNNER_LABEL_RE.fullmatch(label)
        and label.lower() not in _YAML_NON_STRING_KEYWORDS
    ):
        try:
            parsed = yaml.safe_load(label)
        except yaml.YAMLError:
            parsed = None
        if type(parsed) is str and parsed == label:
            return label
    return json.dumps(label, ensure_ascii=False)


def _local_audit_runner_labels_yaml(
    labels: Sequence[str] | str,
    local_audit_runner_label: str,
) -> str:
    """Render runs-on labels for self-hosted local audits.

    Defaults to ``self-hosted, macOS, <local_audit_runner_label>`` when
    ``owner_surface.local_audit_runner_labels`` is omitted so existing macOS
    workflows stay byte-for-byte identical.
    """

    if isinstance(labels, str):
        items = _csv_items(labels)
    else:
        items = tuple(str(item).strip() for item in labels if str(item).strip())
    if not items:
        return f"self-hosted, macOS, {_yaml_runner_label(local_audit_runner_label)}"
    return ", ".join(_yaml_runner_label(item) for item in items)


def _yaml_scalar(value: Any) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _shell_literal(value: Any) -> str:
    return shlex.quote(str(value))


def _python_syntax_check_command(path_expression: str) -> str:
    code = (
        "from pathlib import Path; "
        "import sys; "
        "path = Path(sys.argv[1]); "
        "compile(path.read_text(encoding='utf-8'), str(path), 'exec')"
    )
    return f"python3 -c {shlex.quote(code)} {path_expression}"


def _yaml_inline_list(items: Sequence[str]) -> str:
    return ", ".join(_yaml_scalar(item) for item in items)


def _owner_surface_config(config: Mapping[str, Any]) -> dict[str, str]:
    raw = config.get("owner_surface")
    surface = raw if isinstance(raw, Mapping) else {}
    rendered: dict[str, str] = {}
    for key, default in OWNER_SURFACE_DEFAULTS.items():
        if key == "lane_runner_labels":
            rendered[key] = ",".join(_lane_runner_label_items(surface.get(key)))
            continue
        if key == "local_audit_runner_labels":
            raw_labels = surface.get(key)
            if key in surface and raw_labels is not None:
                if isinstance(raw_labels, list) and any(
                    isinstance(item, str) and "," in item for item in raw_labels
                ):
                    raise ConfigError(
                        "owner_surface.local_audit_runner_labels items must not contain commas"
                    )
                normalized_items = _csv_items(raw_labels)
                if not normalized_items:
                    raise ConfigError(
                        "owner_surface.local_audit_runner_labels must specify at least one "
                        "runner label including 'self-hosted'"
                    )
                if "self-hosted" not in {item.lower() for item in normalized_items}:
                    raise ConfigError(
                        "owner_surface.local_audit_runner_labels must include 'self-hosted' "
                        "so local CLI audits never target GitHub-hosted runners"
                    )
                rendered[key] = ",".join(normalized_items)
            else:
                rendered[key] = ""
            continue
        if key in {"phase_labels", "lane_runner_trusted_authors"}:
            rendered[key] = _csv_value(surface.get(key), default)
            continue
        value = surface.get(key, default)
        if key == "gate_override_label" and key in surface and value is not None:
            rendered[key] = str(value).strip()
            continue
        rendered[key] = str(value).strip() if value is not None else default
        if not rendered[key]:
            rendered[key] = default
    if rendered.get("local_audit_runner_label") and "," in rendered["local_audit_runner_label"]:
        raise ConfigError("owner_surface.local_audit_runner_label must not contain commas")
    if rendered.get("local_audit_runner_labels"):
        label_items = _csv_items(rendered["local_audit_runner_labels"])
        explicit_singular = str(surface.get("local_audit_runner_label") or "").strip()
        if explicit_singular:
            if explicit_singular.lower() not in {item.lower() for item in label_items}:
                raise ConfigError(
                    f"owner_surface.local_audit_runner_label ({explicit_singular!r}) must appear in "
                    "owner_surface.local_audit_runner_labels so gate-health monitors the same "
                    "runner as generated workflows"
                )
        else:
            custom = [
                item
                for item in label_items
                if item.lower() not in _BUILTIN_SELF_HOSTED_RUNNER_LABELS
            ]
            if custom:
                rendered["local_audit_runner_label"] = custom[0]
            elif label_items:
                rendered["local_audit_runner_label"] = label_items[-1]
    return rendered


def _owner_surface_workflow_entry(
    path: str,
    copy_from: str,
    source_name: str,
    owner_surface: Mapping[str, str],
) -> dict[str, str]:
    return {
        "path": path,
        "source": source_name,
        "copy_from": copy_from,
        "package_copy_from": copy_from,
        "owner_login": owner_surface["owner_login"],
        "needs_owner_label": owner_surface["needs_owner_label"],
        "owner_decision_label": owner_surface["owner_decision_label"],
        "owner_sitting_label": owner_surface["owner_sitting_label"],
        "gate_override_label": owner_surface["gate_override_label"],
        "status_issue": owner_surface["status_issue"],
        "weekly_status_cron": owner_surface["weekly_cron"],
        "ready_label": owner_surface["ready_label"],
        "phase_labels": owner_surface["phase_labels"],
        "reviewer_spend_path": owner_surface["reviewer_spend_path"],
        "reviewer_value_report_path": owner_surface["reviewer_value_report_path"],
    }


def _local_audit_entries(
    selected_lanes: Mapping[str, Mapping[str, Any]],
    audit_settings: code_mower_audit_limits.AuditLimitSettings | None = None,
) -> tuple[dict[str, str], ...]:
    settings = audit_settings or code_mower_audit_limits.AuditLimitSettings()
    entries: list[dict[str, str]] = []
    for lane_id, lane in selected_lanes.items():
        if lane.get("driver") != "local_cli":
            continue
        provider_config = lane.get("provider_config", {})
        if provider_config.get("local_audit_eligible") is False:
            raise ConfigError(
                f"local audit lane {lane_id!r} is not available yet: it declares "
                "local_audit_eligible=false because the executable wrapper is not "
                "registered until #746. Choose an available local audit provider "
                "(for example claude or codex), or remove it from the profile."
            )
        trailer_lane = _trailer_lane_name(lane_id, lane)
        if trailer_lane == "antigravity_cli" and not _lane_uses_attested_publication(trailer_lane, lane):
            continue
        wrapper = LOCAL_AUDIT_WRAPPERS.get(trailer_lane)
        if wrapper is None:
            continue
        labels = _labels_for(lane)
        entries.append(
            {
                "lane": trailer_lane,
                "display_name": _display_name(trailer_lane),
                "needs_label": str(labels["needs"]),
                "token_env": _audit_token_env(lane),
                "script": wrapper,
                "audit_budget_usd": settings.budget_usd,
                "audit_max_diff_bytes": str(settings.max_diff_bytes),
                "audit_max_diff_hard_limit_bytes": str(
                    settings.max_diff_hard_limit_bytes
                ),
            }
        )
    return tuple(entries)


def _actions_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _local_audit_label_expression(entries: tuple[dict[str, str], ...], source: str) -> str:
    label_path = "github.event.label.name" if source == "event" else "github.event.pull_request.labels.*.name"
    if source == "event":
        return " || ".join(
            f"{label_path} == {_actions_string(entry['needs_label'])}" for entry in entries
        )
    return " || ".join(
        "contains({label_path}, {label})".format(
            label_path=label_path,
            label=_actions_string(entry["needs_label"]),
        )
        for entry in entries
    )


def _local_audit_recompute_gate_job(enabled: bool) -> str:
    if not enabled:
        return ""
    return (
        "\n  recompute_gate:\n"
        "    name: recompute Code Mower gate\n"
        "    needs: [prepare, audit]\n"
        "    if: >-\n"
        "      always() &&\n"
        "      needs.audit.result != 'success' &&\n"
        "      needs.prepare.outputs.ready == 'true' &&\n"
        "      needs.prepare.outputs.pr_number != '' &&\n"
        "      needs.prepare.outputs.head_sha != ''\n"
        "    runs-on: ubuntu-latest\n"
        "    timeout-minutes: 5\n"
        "    permissions:\n"
        "      actions: write\n"
        "    steps:\n"
        "      - name: Check optional GitHub App token configuration\n"
        "        id: app-token-check\n"
        "        env:\n"
        "          HAS_APP_ID: ${{ secrets.CODE_MOWER_APP_ID != '' }}\n"
        "          HAS_APP_PRIVATE_KEY: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY != '' }}\n"
        "        run: |\n"
        "          if [ \"${HAS_APP_ID}\" = \"true\" ] && [ \"${HAS_APP_PRIVATE_KEY}\" = \"true\" ]; then\n"
        "            echo \"enabled=true\" >> \"${GITHUB_OUTPUT}\"\n"
        "          else\n"
        "            echo \"enabled=false\" >> \"${GITHUB_OUTPUT}\"\n"
        "          fi\n"
        "      - name: Mint optional GitHub App installation token\n"
        "        id: app-token\n"
        "        if: steps.app-token-check.outputs.enabled == 'true'\n"
        "        continue-on-error: true\n"
        "        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc\n"
        "        env:\n"
        "          NODE_USE_ENV_PROXY: \"1\"\n"
        "        with:\n"
        "          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n"
        "          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n"
        "          permission-actions: write\n"
        "      - name: Dispatch Code Mower gate recomputation\n"
        "        env:\n"
        "          GH_TOKEN: ${{ steps.app-token.outputs.token || github.token }}\n"
        "          PR_NUMBER: ${{ needs.prepare.outputs.pr_number }}\n"
        "          HEAD_SHA: ${{ needs.prepare.outputs.head_sha }}\n"
        "        run: |\n"
        "          set -euo pipefail\n"
        "          gh workflow run code-mower-gate.yml \\\n"
        "            --repo \"${GITHUB_REPOSITORY}\" \\\n"
        "            --ref \"${{ github.event.repository.default_branch }}\" \\\n"
        "            -f \"pr_number=${PR_NUMBER}\" \\\n"
        "            -f \"head_sha=${HEAD_SHA}\""
    )


def _local_audit_workflow_entry(
    entries: tuple[dict[str, str], ...],
    *,
    local_audit_runner_label: str = LOCAL_AUDIT_RUNNER_LABEL,
    local_audit_runner_labels: Sequence[str] | str = "",
    local_audit_runner_enabled_var: str = "CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED",
    gate_enabled: bool = True,
) -> dict[str, str]:
    token_envs = sorted({entry["token_env"] for entry in entries
                        if entry["token_env"] and entry["lane"] not in ATTESTED_LOCAL_AUDIT_LANES})
    token_assignments = "\n".join(
        f"          {token_env}: ${{{{ matrix.lane.lane != 'codex' && matrix.lane.lane != 'claude' && matrix.lane.lane != 'antigravity_cli' && secrets.{token_env} || '' }}}}"
        for token_env in token_envs
    )
    return {
        "path": LOCAL_AUDIT_WORKFLOW_PATH,
        "source": LOCAL_AUDIT_WORKFLOW_SOURCE,
        "copy_from": LOCAL_AUDIT_WORKFLOW_TEMPLATE,
        "package_copy_from": LOCAL_AUDIT_WORKFLOW_TEMPLATE,
        "local_audit_lanes_json": json.dumps(list(entries), sort_keys=True),
        "local_audit_label_match": _local_audit_label_expression(entries, "event"),
        "local_audit_label_contains": _local_audit_label_expression(entries, "pull_request"),
        "local_audit_runner_label": local_audit_runner_label,
        "local_audit_runner_labels": _local_audit_runner_labels_yaml(
            local_audit_runner_labels,
            local_audit_runner_label,
        ),
        "local_audit_runner_enabled_var": local_audit_runner_enabled_var,
        "local_audit_token_env_assignments": token_assignments,
        "local_audit_legacy_trigger": (
            "  pull_request_target:\n    types: [opened, synchronize, labeled]"
            if any(entry["lane"] == "devin_cli" for entry in entries) else ""),
        "local_audit_recompute_gate_job": _local_audit_recompute_gate_job(gate_enabled),
    }


def _var_env_assignments(names: Sequence[str], *, indent: str = "          ") -> str:
    unique = sorted({str(name).strip() for name in names if str(name).strip()})
    return "\n".join(
        f"{indent}{name}: ${{{{ vars.{name} || '' }}}}"
        for name in unique
    )


def _builder_authors_for_lane(
    builder_lane: str,
    author_exclusion: Mapping[str, Any],
) -> str:
    author_map = _identity_section(author_exclusion, "authors")
    normalized_builder = builder_lane.replace("_", "-").lower()
    return ",".join(
        author
        for author, lane in sorted(author_map.items())
        if str(lane).replace("_", "-").lower() == normalized_builder
    )


def _gate_health_lane_entry(
    lane_id: str,
    lane: Mapping[str, Any],
    author_exclusion: Mapping[str, Any],
) -> dict[str, str]:
    labels = _labels_for(lane)
    trailer_lane = _trailer_lane_name(lane_id, lane)
    author_lane = _author_lane_name(lane_id, lane)
    github_actions_workflows = (
        _audit_workflow_paths(trailer_lane, lane) if lane.get("driver") == "local_cli" else ""
    )
    return {
        "id": lane_id,
        "author_lane": author_lane,
        "display_name": _display_name(trailer_lane),
        "needs": str(labels["needs"]),
        "done": str(labels["done"]),
        "blocked": str(labels["blocked"]),
        "builder_label": f"builder:{author_lane}",
        "builder_authors": _builder_authors_for_lane(author_lane, author_exclusion),
        "bot_authors": _bot_author_csv(_default_bot_authors_for_lane(lane_id, lane), lane),
        "authors_env": _authors_env_for_lane(lane_id, lane),
        "github_actions_workflows": github_actions_workflows,
    }


def _gate_health_workflow_entry(
    selected_lanes: Mapping[str, Mapping[str, Any]],
    owner_surface: Mapping[str, str],
    *,
    author_exclusion_json: str,
    include_local_audit_runner: bool,
) -> dict[str, str]:
    author_exclusion = json.loads(author_exclusion_json)
    audit_lanes = [
        _gate_health_lane_entry(lane_id, lane, author_exclusion)
        for lane_id, lane in selected_lanes.items()
        if lane.get("type") == "audit"
    ]
    return {
        "path": GATE_HEALTH_WORKFLOW_PATH,
        "source": "code-mower-gate-health-workflow-template",
        "copy_from": GATE_HEALTH_WORKFLOW_TEMPLATE,
        "package_copy_from": GATE_HEALTH_WORKFLOW_TEMPLATE,
        "gate_health_lanes_json": json.dumps(
            audit_lanes,
            separators=(",", ":"),
            sort_keys=True,
        ),
        "gate_health_author_env_assignments": _var_env_assignments(
            [lane.get("authors_env", "") for lane in audit_lanes]
        ),
        "gate_health_cron": owner_surface["gate_health_cron"],
        "gate_health_max_wait_minutes": owner_surface["gate_health_max_wait_minutes"],
        "gate_health_liveness_minutes": owner_surface["gate_health_liveness_minutes"],
        "local_audit_runner_label": owner_surface["local_audit_runner_label"] if include_local_audit_runner else "",
        "local_audit_runner_labels_csv": (
            (
                owner_surface["local_audit_runner_labels"]
                or f"self-hosted,macOS,{owner_surface['local_audit_runner_label']}"
            )
            if include_local_audit_runner
            else ""
        ),
        "needs_owner_label": owner_surface["needs_owner_label"],
        "owner_sitting_label": owner_surface["owner_sitting_label"],
        "owner_login": owner_surface["owner_login"],
        "status_issue": owner_surface["status_issue"],
    }


def _agent_pr_labeler_workflow_entry(
    rules: Sequence[Mapping[str, Any]],
    audit_lanes: Sequence[Mapping[str, str]],
    owner_surface: Mapping[str, str],
    *,
    authors: Mapping[str, str] | None = None,
    trusted_authors: Mapping[str, Mapping[str, str]] | None = None,
    exclude_author: bool = True,
    clear_stale_lanes: Sequence[str] = (),
) -> dict[str, str]:
    trusted_map = {k: dict(v) for k, v in sorted((trusted_authors or {}).items())}
    return {
        "path": AGENT_PR_LABELER_WORKFLOW_PATH,
        "source": "agent-pr-labeler-workflow-template",
        "copy_from": AGENT_PR_LABELER_WORKFLOW_TEMPLATE,
        "package_copy_from": AGENT_PR_LABELER_WORKFLOW_TEMPLATE,
        "agent_pr_rules_json": json.dumps(list(rules), separators=(",", ":"), sort_keys=True),
        "agent_pr_authors_json": json.dumps(
            dict(sorted((authors or {}).items())),
            separators=(",", ":"),
            sort_keys=True,
        ),
        "agent_pr_audit_lanes_json": json.dumps(
            list(audit_lanes),
            separators=(",", ":"),
            sort_keys=True,
        ),
        "agent_pr_trusted_authors_json": json.dumps(
            trusted_map,
            separators=(",", ":"),
            sort_keys=True,
        ),
        "agent_pr_author_env_assignments": _var_env_assignments(
            [str(item.get("authors_env") or "") for item in trusted_map.values()]
        ),
        "agent_pr_clear_stale_lanes_json": json.dumps(
            sorted(set(clear_stale_lanes)),
            separators=(",", ":"),
            sort_keys=True,
        ),
        "agent_pr_exclude_author": "true" if exclude_author else "false",
        "dispatch_token_env": owner_surface["dispatch_token_env"],
    }


def _fix_round_dispatch_workflow_entry(
    rules: Sequence[Mapping[str, str]],
    audit_lanes: Sequence[Mapping[str, str]],
    owner_surface: Mapping[str, str],
) -> dict[str, str]:
    return {
        "path": FIX_ROUND_DISPATCH_WORKFLOW_PATH,
        "source": "fix-round-dispatch-workflow-template",
        "copy_from": FIX_ROUND_DISPATCH_WORKFLOW_TEMPLATE,
        "package_copy_from": FIX_ROUND_DISPATCH_WORKFLOW_TEMPLATE,
        "fix_round_rules_json": json.dumps(list(rules), separators=(",", ":"), sort_keys=True),
        "fix_round_audit_lanes_json": json.dumps(
            list(audit_lanes),
            separators=(",", ":"),
            sort_keys=True,
        ),
        "dispatch_token_env": owner_surface["dispatch_token_env"],
        "needs_owner_label": owner_surface["needs_owner_label"],
    }


def _build_loop_owner_labels(owner_surface: Mapping[str, str]) -> list[str]:
    labels = (
        owner_surface["needs_owner_label"],
        owner_surface["owner_decision_label"],
        owner_surface["owner_sitting_label"],
    )
    return [label for label in labels if label]


def _canonical_builder_lane(raw_name: str) -> str:
    normalized = raw_name.strip().replace("_", "-").lower()
    if not normalized:
        raise ConfigError("--builders requires at least one lane name")
    lane = BUILDER_ALIAS_TO_LANE.get(normalized, normalized)
    if not BUILDER_LANE_NAME_RE.fullmatch(lane):
        raise ConfigError(
            f"builder lane {raw_name!r} must match [A-Za-z0-9][A-Za-z0-9_-]*"
        )
    return lane


def _parse_builder_lanes(raw_builders: str | None) -> tuple[str, ...]:
    if raw_builders is None:
        return ()
    raw_items = [
        item.strip()
        for chunk in raw_builders.split(",")
        for item in chunk.split()
        if item.strip()
    ]
    if not raw_items:
        raise ConfigError("--builders requires at least one lane name")
    lanes: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        lane = _canonical_builder_lane(item)
        if lane in seen:
            continue
        seen.add(lane)
        lanes.append(lane)
    return tuple(lanes)


def _builder_mention_overrides(raw_builders: str | None) -> dict[str, str]:
    overrides, seen = {}, set()
    for item in (tok.strip() for chunk in (raw_builders or "").split(",") for tok in chunk.split() if tok.strip()):
        raw_norm, lane = item.replace("_", "-").lower(), _canonical_builder_lane(item)
        if lane not in seen:
            seen.add(lane)
            if raw_norm != lane and raw_norm in BUILDER_DEFAULT_MENTIONS:
                overrides[lane] = BUILDER_DEFAULT_MENTIONS[raw_norm]
    return overrides


def _builder_doc_slug(builder_lane: str) -> str:
    return BUILDER_DEFAULT_DOC_SLUGS.get(builder_lane, builder_lane)


def _builder_mention(builder_lane: str, fix_round_rules: Sequence[Mapping[str, Any]], *, mention_overrides: Mapping[str, str] | None = None) -> str:
    for rule in fix_round_rules:
        if str(rule.get("builder_lane") or "") == builder_lane and (mention := str(rule.get("mention") or "").strip()):
            return mention_overrides[builder_lane] if mention_overrides and builder_lane in mention_overrides and mention == BUILDER_DEFAULT_MENTIONS.get(builder_lane) else mention
    if mention_overrides and builder_lane in mention_overrides:
        return mention_overrides[builder_lane]
    return BUILDER_DEFAULT_MENTIONS.get(builder_lane, f"{_display_name(builder_lane)} lane -")


def _builder_audit_need_labels(
    builder_lane: str,
    audit_lanes: Sequence[Mapping[str, str]],
) -> tuple[str, ...]:
    labels: list[str] = []
    for lane in audit_lanes:
        if str(lane.get("author_lane") or lane.get("id") or "") == builder_lane:
            continue
        needs = str(lane.get("needs") or "")
        if needs:
            labels.append(needs)
    if not labels:
        labels.extend(str(lane.get("needs") or "") for lane in audit_lanes if lane.get("needs"))
    return tuple(dict.fromkeys(labels))


def _builder_dispatch_lane_entries(
    builder_lanes: Sequence[str],
    audit_lanes: Sequence[Mapping[str, str]],
    author_exclusion: Mapping[str, Any],
    fix_round_rules: Sequence[Mapping[str, Any]],
    *,
    mention_overrides: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], ...]:
    labels_by_lane = _builder_labels_by_lane(author_exclusion)
    entries: list[dict[str, Any]] = []
    for builder_lane in dict.fromkeys(_canonical_builder_lane(str(b)) for b in builder_lanes):
        doc_slug = _builder_doc_slug(builder_lane)
        audit_labels = _builder_audit_need_labels(builder_lane, audit_lanes)
        doc_template_slug = (
            doc_slug if builder_lane in BUILDER_DEFAULT_DOC_SLUGS else "generic"
        )
        builder_label = labels_by_lane.get(builder_lane) or f"builder:{builder_lane}"
        dispatch_label = f"dispatched:{builder_lane}"
        entries.append(
            {
                "lane": builder_lane,
                "display_name": _display_name(builder_lane),
                "builder_label": builder_label,
                "builder_labels": list(_builder_label_aliases(author_exclusion, builder_lane)),
                "dispatch_label": dispatch_label,
                "dispatch_labels": list(_builder_dispatch_label_aliases(builder_lane)),
                "mention": _builder_mention(builder_lane, fix_round_rules, mention_overrides=mention_overrides),
                "doc": f"lanes/{doc_slug}.md",
                "doc_target": f"docs/lanes/{doc_slug}.md",
                "doc_template": f"templates/lanes/{doc_template_slug}.md",
                "audit_labels": ",".join(audit_labels),
                "audit_labels_display": ", ".join(audit_labels) if audit_labels else "none",
                "mac_runner": "true" if builder_lane in MAC_RUNNER_BUILDER_LANES else "false",
            }
        )
    return tuple(entries)


def _build_loop_trusted_authors(
    owner_surface: Mapping[str, str],
    decision_authorities: Sequence[str],
) -> tuple[str, ...]:
    trusted_authors = [
        *decision_authorities,
        *_csv_items(owner_surface["lane_runner_trusted_authors"], ""),
    ]
    return tuple(dict.fromkeys(trusted_authors))


def _dispatch_lanes_workflow_entry(
    builder_entries: Sequence[Mapping[str, Any]],
    owner_surface: Mapping[str, str],
    *,
    decision_authorities: Sequence[str] = (),
) -> dict[str, str]:
    owner_labels = _build_loop_owner_labels(owner_surface)
    return {
        "path": BUILDER_DISPATCH_WORKFLOW_PATH,
        "source": "builder-dispatch-workflow-template",
        "copy_from": BUILDER_DISPATCH_WORKFLOW_TEMPLATE,
        "package_copy_from": BUILDER_DISPATCH_WORKFLOW_TEMPLATE,
        "builder_dispatch_lanes_json": json.dumps(
            list(builder_entries),
            separators=(",", ":"),
            sort_keys=True,
        ),
        "builder_dispatch_cron": owner_surface["builder_dispatch_cron"],
        "build_loop_ready_label": owner_surface["ready_label"],
        "build_loop_owner_labels_json": json.dumps(
            [label for label in owner_labels if label],
            separators=(",", ":"),
        ),
        "build_loop_max_wip": owner_surface["builder_wip_cap"],
        "dispatch_token_env": owner_surface["dispatch_token_env"],
        "build_loop_trusted_authors_json": json.dumps(
            _build_loop_trusted_authors(owner_surface, decision_authorities),
            separators=(",", ":"),
        ),
    }


def _lane_mac_runner_workflow_entry(
    builder_entries: Sequence[Mapping[str, str]],
    owner_surface: Mapping[str, str],
) -> dict[str, str]:
    mac_lanes = [
        str(entry["lane"])
        for entry in builder_entries
        if str(entry.get("mac_runner") or "") == "true"
    ]
    labels = _lane_runner_label_items(owner_surface["lane_runner_labels"])
    max_minutes = code_mower_audit_limits.parse_positive_int(
        owner_surface["lane_runner_max_minutes"],
        field_name="owner_surface.lane_runner_max_minutes",
    )
    return {
        "path": LANE_MAC_RUNNER_WORKFLOW_PATH,
        "source": "lane-mac-runner-workflow-template",
        "copy_from": LANE_MAC_RUNNER_WORKFLOW_TEMPLATE,
        "package_copy_from": LANE_MAC_RUNNER_WORKFLOW_TEMPLATE,
        "lane_mac_runner_lanes_yaml": _yaml_inline_list(mac_lanes),
        "lane_mac_runner_lanes_display": ", ".join(mac_lanes),
        "lane_mac_runner_labels": _yaml_inline_list(labels),
        "lane_mac_runner_enabled_var": owner_surface["lane_runner_enabled_var"],
        "lane_mac_runner_cron": owner_surface["lane_runner_cron"],
        "lane_mac_runner_max_minutes": owner_surface["lane_runner_max_minutes"],
        "lane_mac_runner_timeout_minutes": str(
            max_minutes + LANE_MAC_RUNNER_TIMEOUT_GRACE_MINUTES
        ),
    }


def _lane_mac_runner_script_entry(
    builder_entries: Sequence[Mapping[str, str]],
    audit_lanes: Sequence[Mapping[str, str]],
    owner_surface: Mapping[str, str],
    *,
    config: Mapping[str, Any],
    decision_authorities: Sequence[str],
) -> dict[str, str]:
    mac_lanes = [
        str(entry["lane"])
        for entry in builder_entries
        if str(entry.get("mac_runner") or "") == "true"
    ]
    blocked_labels = [
        str(entry.get("blocked") or "")
        for entry in audit_lanes
        if str(entry.get("blocked") or "")
    ]
    audit_labels = {
        str(entry["author_lane"]): {
            "blocked": str(entry.get("blocked") or ""),
            "done": str(entry.get("done") or ""),
            "needs": str(entry.get("needs") or ""),
        }
        for entry in audit_lanes
    }
    builder_labels = {
        str(entry["lane"]): str(entry["builder_label"])
        for entry in builder_entries
        if str(entry.get("mac_runner") or "") == "true"
    }
    identity = config.get("builder_identity")
    identity = identity if isinstance(identity, Mapping) else {}
    configured_prefixes = _identity_section(identity, "branch_prefixes")
    branch_prefixes: dict[str, list[str]] = {
        lane: [f"{lane}/"] for lane in mac_lanes
    }
    for prefix, lane in sorted(configured_prefixes.items()):
        branch_prefixes.setdefault(lane, [])
        if prefix not in branch_prefixes[lane]:
            branch_prefixes[lane].append(prefix)
    # Provenance covers every configured builder lane, local or not, so a PR
    # carrying another builder's label or author reads as a conflict rather
    # than as unowned. Which lanes this runner may execute stays mac_lanes.
    builder_lanes = list(dict.fromkeys([
        *(str(entry["lane"]) for entry in builder_entries),
        *_identity_section(identity, "labels", canonicalize_lanes=True).values(),
    ]))
    provenance_labels: dict[str, str] = {}
    for entry in builder_entries:
        lane = str(entry["lane"])
        aliases = entry.get("builder_labels")
        labels = [str(entry["builder_label"])]
        if isinstance(aliases, (list, tuple)):
            labels.extend(str(label) for label in aliases)
        for label in labels:
            if label:
                provenance_labels.setdefault(label, lane)
    for label, lane in sorted(
        _identity_section(identity, "labels", canonicalize_lanes=True).items()
    ):
        if lane in builder_lanes:
            provenance_labels.setdefault(label, lane)
            builder_labels.setdefault(lane, label)
    builder_authors = {
        login: lane
        for login, lane in sorted(
            _identity_section(identity, "authors", canonicalize_lanes=True).items()
        )
        if lane in builder_lanes
    }
    return {
        "path": LANE_MAC_RUNNER_SCRIPT_PATH,
        "source": "lane-mac-runner-script-template",
        "copy_from": LANE_MAC_RUNNER_SCRIPT_TEMPLATE,
        "package_copy_from": LANE_MAC_RUNNER_SCRIPT_TEMPLATE,
        "package_copy_first": True,
        "mode": "0755",
        "lane_mac_runner_allowed_case": "|".join(mac_lanes) or "codex|claude",
        "lane_mac_runner_builder_labels_json": json.dumps(
            builder_labels,
            separators=(",", ":"),
            sort_keys=True,
        ),
        "lane_mac_runner_branch_prefixes_json": json.dumps(
            branch_prefixes,
            separators=(",", ":"),
            sort_keys=True,
        ),
        "lane_mac_runner_provenance_labels_json": json.dumps(
            provenance_labels,
            separators=(",", ":"),
            sort_keys=True,
        ),
        "lane_mac_runner_builder_authors_json": json.dumps(
            builder_authors,
            separators=(",", ":"),
            sort_keys=True,
        ),
        "lane_mac_runner_branch_policy_json": json.dumps(
            branch_policy.configured_policies(config),
            separators=(",", ":"),
            sort_keys=True,
        ),
        "lane_mac_runner_blocked_labels_jq": " or ".join(
            f'.name=={json.dumps(label)}' for label in blocked_labels
        )
        or "false",
        "lane_mac_runner_audit_labels_json": json.dumps(
            audit_labels,
            separators=(",", ":"),
            sort_keys=True,
        ),
        "lane_mac_runner_owner_labels_json": json.dumps(
            _build_loop_owner_labels(owner_surface),
            separators=(",", ":"),
        ),
        "lane_mac_runner_trusted_authors": ",".join(
            _build_loop_trusted_authors(owner_surface, decision_authorities)
        ),
        "build_loop_ready_label": owner_surface["ready_label"],
        "needs_owner_label": owner_surface["needs_owner_label"],
    }


def _lane_standing_file_entry(
    entry: Mapping[str, str],
    owner_surface: Mapping[str, str],
) -> dict[str, str]:
    return {
        "path": str(entry["doc_target"]),
        "source": "lane-standing-instructions-template",
        "copy_from": str(entry["doc_template"]),
        "package_copy_from": str(entry["doc_template"]),
        "lane_name": str(entry["lane"]),
        "lane_display_name": str(entry["display_name"]),
        "builder_label": str(entry["builder_label"]),
        "required_audit_labels": str(entry["audit_labels_display"]),
        "needs_owner_label": owner_surface["needs_owner_label"],
    }


def _lane_standing_readme_entry(
    builder_entries: Sequence[Mapping[str, str]],
    owner_surface: Mapping[str, str],
) -> dict[str, str]:
    rows = "\n".join(
        "| {display} | `{doc}` | `{builder_label}` | `{dispatch_label}` | {trigger} |".format(
            display=entry["display_name"],
            doc=entry["doc"],
            builder_label=entry["builder_label"],
            dispatch_label=entry["dispatch_label"],
            trigger=(
                "Mac runner"
                if str(entry.get("mac_runner") or "") == "true"
                else f"{entry['mention']} dispatch comment"
            ),
        )
        for entry in builder_entries
    )
    return {
        "path": LANE_STANDING_README_PATH,
        "source": "lane-standing-readme-template",
        "copy_from": LANE_STANDING_README_TEMPLATE,
        "package_copy_from": LANE_STANDING_README_TEMPLATE,
        "builder_lane_rows": rows,
        "build_loop_ready_label": owner_surface["ready_label"],
        "needs_owner_label": owner_surface["needs_owner_label"],
        "owner_blocking_labels": ", ".join(
            f"`{label}`" for label in _build_loop_owner_labels(owner_surface)
        ),
        "build_loop_max_wip": owner_surface["builder_wip_cap"],
        "dispatch_token_env": owner_surface["dispatch_token_env"],
        "dispatch_token_expires_var": owner_surface["dispatch_token_expires_var"],
        "lane_mac_runner_enabled_var": owner_surface["lane_runner_enabled_var"],
    }


def _gate_lane_entry(lane_id: str, lane: Mapping[str, Any]) -> dict[str, Any]:
    labels = _labels_for(lane)
    trailer_lane = _trailer_lane_name(lane_id, lane)
    github_actions_workflows = _audit_workflow_paths(trailer_lane, lane) if lane.get("driver") == "local_cli" else ""
    entry: dict[str, Any] = {
        "id": lane_id,
        "author_lane": _author_lane_name(lane_id, lane),
        "display_name": _display_name(trailer_lane),
        "done": str(labels["done"]),
        "blocked": str(labels["blocked"]),
        "decision_coverage": _decision_coverage_for_trailer_lane(trailer_lane),
        "builder_label": f"builder:{trailer_lane}",
        "bot_authors": _bot_author_csv(_default_trailer_bot_authors(trailer_lane), lane),
        "authors_env": _authors_env_for_lane(lane_id, lane),
        "github_actions_workflows": github_actions_workflows,
    }
    trigger_policy = str(lane.get("trigger_policy") or "").strip().lower()
    if lane.get("enabled_by_default") is False or trigger_policy == "manual":
        entry["needs"] = str(labels["needs"])
        entry["enabled_by_default"] = False
        if trigger_policy:
            entry["trigger_policy"] = trigger_policy
    return entry


def _legacy_gate_lanes_payload(
    lanes: Sequence[Mapping[str, Any]],
    *,
    strip_antigravity_v220: bool = True,
) -> list[dict[str, Any]]:
    legacy: list[dict[str, Any]] = []
    for ln in lanes:
        if not isinstance(ln, Mapping):
            continue
        item = {k: v for k, v in ln.items() if k not in {"needs", "enabled_by_default", "trigger_policy"}}
        if strip_antigravity_v220 and (
            item.get("builder_label") == "builder:antigravity_cli" or item.get("id") == "antigravity_cli"
        ):
            item["bot_authors"] = ",".join(
                a for a in str(item.get("bot_authors") or "").split(",") if a and a != "github-actions[bot]"
            )
            item["decision_coverage"] = False
        legacy.append(item)
    return legacy


def _identity_section(
    raw_identity: Mapping[str, Any],
    section: str,
    *,
    canonicalize_lanes: bool = False,
) -> dict[str, str]:
    raw_section = raw_identity.get(section)
    if not isinstance(raw_section, Mapping):
        return {}
    out: dict[str, str] = {}
    for key, value in raw_section.items():
        key_text = str(key)
        lane = str(value)
        if not key_text or not lane:
            continue
        if canonicalize_lanes:
            lane = _canonical_builder_lane(lane)
        out[key_text] = lane
    return out


def _author_exclusion_payload(
    config: Mapping[str, Any],
    selected_lanes: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    from .audit_labeler_lib import lineage_identity
    payload = lineage_identity(config).to_mapping()
    for label, lane in tuple(payload["labels"].items()):
        if label in BUILDER_LEGACY_BUILDER_LABELS.get(lane, ()):
            payload["labels"].setdefault(f"builder:{lane}", lane)
    for lane_id, lane in selected_lanes.items():
        if lane.get("type") == "audit":
            raw_author_lane = _author_lane_name(lane_id, lane)
            author_lane = _canonical_builder_lane(raw_author_lane)
            payload["labels"].setdefault(f"builder:{author_lane}", author_lane)
            if raw_author_lane != author_lane:
                payload["labels"].setdefault(f"builder:{raw_author_lane}", author_lane)
    return payload


def _author_exclusion_json(
    config: Mapping[str, Any],
    selected_lanes: Mapping[str, Mapping[str, Any]],
) -> str:
    return json.dumps(
        _author_exclusion_payload(config, selected_lanes),
        separators=(",", ":"),
        sort_keys=True,
    )


def _audit_rearm_entries(
    selected_lanes: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, str], ...]:
    entries: list[dict[str, str]] = []
    for lane_id, lane in selected_lanes.items():
        if lane.get("type") != "audit" or not lane.get("merge_authority"):
            continue
        labels = _labels_for(lane)
        entries.append(
            {
                "id": lane_id,
                "author_lane": _author_lane_name(lane_id, lane),
                "needs": str(labels["needs"]),
                "done": str(labels["done"]),
                "blocked": str(labels["blocked"]),
            }
        )
    return tuple(entries)


def _builder_labels_by_lane(author_exclusion: Mapping[str, Any]) -> dict[str, str]:
    labels = _identity_section(author_exclusion, "labels")
    labels_lower = {key.strip().lower(): val for key, val in labels.items()}
    out: dict[str, str] = {}
    labels_by_lane: dict[str, list[str]] = {}
    for label, lane in sorted(labels.items()):
        if label.startswith("builder:"):
            labels_by_lane.setdefault(lane, []).append(label)
    for lane, lane_labels in sorted(labels_by_lane.items()):
        default_label = f"builder:{lane}"
        legacy_labels = set(BUILDER_LEGACY_BUILDER_LABELS.get(lane, ()))
        if legacy_labels and default_label in lane_labels:
            out[lane] = default_label
            continue
        custom_labels = [label for label in lane_labels if label not in legacy_labels]
        if custom_labels:
            out[lane] = custom_labels[0]
        elif labels_lower.get(default_label) in {None, lane}:
            out[lane] = default_label
        else:
            out[lane] = lane_labels[0]
    return out


def _primary_builder_label(
    author_exclusion: Mapping[str, Any],
    builder_lane: str,
    *,
    labels_by_lane: Mapping[str, str] | None = None,
) -> str:
    labels = _identity_section(author_exclusion, "labels")
    labels_lower = {key.strip().lower(): val for key, val in labels.items()}
    resolved_by_lane = labels_by_lane if labels_by_lane is not None else _builder_labels_by_lane(author_exclusion)
    selected = resolved_by_lane.get(builder_lane) or f"builder:{builder_lane}"
    return selected if labels_lower.get(selected.strip().lower()) in {None, builder_lane} else ""


def _builder_label_aliases(
    author_exclusion: Mapping[str, Any],
    builder_lane: str,
) -> tuple[str, ...]:
    labels = _identity_section(author_exclusion, "labels")
    labels_lower = {key.strip().lower(): val for key, val in labels.items()}
    primary_label = _primary_builder_label(author_exclusion, builder_lane)
    aliases = [
        primary_label,
        *(
            label
            for label, lane in sorted(labels.items())
            if lane == builder_lane and label.startswith("builder:")
        ),
        *(
            label
            for label in BUILDER_LEGACY_BUILDER_LABELS.get(builder_lane, ())
            if labels_lower.get(label) in {None, builder_lane}
        ),
    ]
    return tuple(dict.fromkeys(label for label in aliases if label))


def _builder_dispatch_label_aliases(builder_lane: str) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            (
                f"dispatched:{builder_lane}",
                *BUILDER_LEGACY_DISPATCH_LABELS.get(builder_lane, ()),
            )
        )
    )


def _builder_identity_rule_warnings(
    author_exclusion: Mapping[str, Any],
    rules: Sequence[Mapping[str, Any]],
) -> tuple[str, ...]:
    labels = _identity_section(author_exclusion, "labels")
    labels_lower = {key.strip().lower(): val for key, val in labels.items()}
    labels_by_lane: dict[str, list[str]] = {}
    for label, lane in sorted(labels.items()):
        if label.startswith("builder:"):
            labels_by_lane.setdefault(lane, []).append(label)

    warnings: list[str] = []
    for lane, lane_labels in sorted(labels_by_lane.items()):
        primary_label = _builder_labels_by_lane(author_exclusion).get(lane)
        allowed_aliases = {
            label
            for label in (
                primary_label,
                *(
                    alias
                    for alias in BUILDER_LEGACY_BUILDER_LABELS.get(lane, ())
                    if labels_lower.get(alias) in {None, lane}
                ),
            )
            if label
        }
        unexpected_labels = [label for label in lane_labels if label not in allowed_aliases]
        if unexpected_labels:
            warnings.append(
                f"builder_identity: lane {lane!r} maps multiple builder labels; "
                f"generated automation uses {primary_label!r}"
            )
    for lane in sorted({str(rule.get("builder_lane") or "") for rule in rules}):
        if lane and lane not in labels_by_lane:
            warnings.append(
                f"builder_identity: lane {lane!r} has no matching builder label; "
                f"generated automation will use 'builder:{lane}'"
            )
    return tuple(warnings)


def _agent_pr_label_rules(
    config: Mapping[str, Any],
    author_exclusion: Mapping[str, Any],
) -> tuple[dict[str, Any], ...]:
    identity = config.get("builder_identity")
    identity = identity if isinstance(identity, Mapping) else {}
    prefixes = _identity_section(identity, "branch_prefixes", canonicalize_lanes=True)
    configured_labels = _identity_section(identity, "labels", canonicalize_lanes=True)
    labels_by_lane = _builder_labels_by_lane(author_exclusion)
    rules_by_lane: dict[str, dict[str, Any]] = {}
    for prefix, lane in sorted(prefixes.items()):
        label = _primary_builder_label(author_exclusion, lane, labels_by_lane=labels_by_lane)
        rule = rules_by_lane.setdefault(
            lane,
            {
                "builder_lane": lane,
                "builder_label": label,
                "builder_labels": list(_builder_label_aliases(author_exclusion, lane)),
                "branch_prefixes": [],
            },
        )
        rule["branch_prefixes"].append(prefix)
    for raw_label, lane in sorted(configured_labels.items()):
        if not raw_label.startswith("builder:"):
            continue
        label = labels_by_lane.get(lane) or raw_label
        rules_by_lane.setdefault(
            lane,
            {
                "builder_lane": lane,
                "builder_label": label,
                "builder_labels": list(_builder_label_aliases(author_exclusion, lane)),
                "branch_prefixes": [],
            },
        )
    return tuple(rules_by_lane[lane] for lane in sorted(rules_by_lane))


def _audit_trusted_authors_map(
    selected_lanes: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for lane_id, lane in selected_lanes.items():
        if lane.get("type") != "audit" or not lane.get("merge_authority"):
            continue
        out[lane_id] = {
            "bot_authors": _bot_author_csv(
                _default_bot_authors_for_lane(lane_id, lane), lane
            ),
            "authors_env": _authors_env_for_lane(lane_id, lane),
        }
    return out


def _agent_pr_authors_map(config: Mapping[str, Any]) -> dict[str, str]:
    identity = config.get("builder_identity")
    identity = identity if isinstance(identity, Mapping) else {}
    return _identity_section(identity, "authors", canonicalize_lanes=True)


def _reconcile_thin_workflow_run_workflows(
    preserved_wf_runs: Sequence[str] | None,
    *,
    cur_ci_wfs: Sequence[str],
    legacy_ci_wfs: Sequence[str],
    legacy_ref_ci_wfs: Sequence[str] = (),
    target_ci_wfs: Sequence[str],
) -> tuple[str, ...]:
    defaults = code_mower_agent_rules.DEFAULT_WORKFLOW_RUN_WORKFLOWS
    cur_defaults = tuple(dict.fromkeys((*defaults, *cur_ci_wfs)))
    legacy_defaults = tuple(dict.fromkeys((*defaults, *legacy_ci_wfs)))
    legacy_ref_defaults = tuple(dict.fromkeys((*defaults, *legacy_ref_ci_wfs)))
    effective = tuple(preserved_wf_runs) if preserved_wf_runs else None
    if effective in (cur_defaults, legacy_defaults, legacy_ref_defaults):
        effective = None
    return tuple(dict.fromkeys((*(effective or defaults), *target_ci_wfs)))


def _fix_round_rules(
    config: Mapping[str, Any],
    author_exclusion: Mapping[str, Any],
    *,
    mention_overrides: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], ...]:
    identity = config.get("builder_identity")
    identity = identity if isinstance(identity, Mapping) else {}
    mentions = _identity_section(identity, "fix_round_mentions")
    labels_by_lane = _builder_labels_by_lane(author_exclusion)
    rules_by_lane: dict[str, dict[str, Any]] = {}
    for raw_lane, mention in sorted(mentions.items()):
        lane = _canonical_builder_lane(raw_lane)
        label = _primary_builder_label(author_exclusion, lane, labels_by_lane=labels_by_lane)
        rules_by_lane[lane] = (
            {
                "builder_lane": lane,
                "builder_label": label,
                "builder_labels": list(_builder_label_aliases(author_exclusion, lane)),
                "mention": mention,
            }
        )
    for raw_lane, mention in sorted((mention_overrides or {}).items()):
        lane = _canonical_builder_lane(raw_lane)
        if lane not in rules_by_lane or rules_by_lane[lane]["mention"] == BUILDER_DEFAULT_MENTIONS.get(lane):
            rules_by_lane[lane] = {"builder_lane": lane, "builder_label": _primary_builder_label(author_exclusion, lane, labels_by_lane=labels_by_lane), "builder_labels": list(_builder_label_aliases(author_exclusion, lane)), "mention": mention}
    return tuple(rules_by_lane[lane] for lane in sorted(rules_by_lane))


def _default_branches_from_config(config: Mapping[str, Any] | None) -> tuple[str, ...]:
    repos = config.get("repositories") if isinstance(config, Mapping) else None
    return tuple(dict.fromkeys(b.strip() for r in (repos if isinstance(repos, list) else ()) if isinstance(r, Mapping) and isinstance(b := r.get("default_branch"), str) and b.strip())) or ("main",)


def _extract_pr_branch_patterns(pr_cfg: Mapping[str, Any]) -> tuple[str, ...] | None:
    from .p2_gate_bridge import _UNSUPPORTED_BRANCH_GLOB_CHARS
    if (set(pr_cfg) - {"types", "branches", "branches-ignore"}) or ("types" in pr_cfg and (not isinstance(raw_types := ([pr_cfg["types"]] if isinstance(pr_cfg["types"], str) else pr_cfg["types"]), list) or not {"opened", "synchronize"}.issubset({t.strip().lower() for t in raw_types if isinstance(t, str)}))):
        return None
    has_b, has_bi = "branches" in pr_cfg, "branches-ignore" in pr_cfg
    if not has_b and not has_bi:
        return ()
    items = [raw] if isinstance(raw := (pr_cfg["branches"] if has_b else pr_cfg["branches-ignore"]), str) else raw
    if (has_b and has_bi) or not isinstance(items, list) or not items or any(not isinstance(x, str) or not (p := x.strip()) or p == "!" or any(c in _UNSUPPORTED_BRANCH_GLOB_CHARS for c in p) for x in items) or all(x.strip().startswith("!") for x in items):
        return None
    return tuple(x.strip() for x in items) if has_b else ("**", *((p := x.strip())[1:] if p.startswith("!") else f"!{p}" for x in items))

def _is_unconditional_pr_trigger(on_val: Any, *, default_branches: Sequence[str] = ("main",)) -> bool:
    if on_val == "pull_request" or (isinstance(on_val, list) and "pull_request" in on_val):
        return True
    if not isinstance(on_val, Mapping) or "pull_request" not in on_val:
        return False
    if (pr_cfg := on_val["pull_request"]) is None:
        return True
    if not isinstance(pr_cfg, Mapping) or (pats := _extract_pr_branch_patterns(pr_cfg)) is None:
        return False
    from .p2_gate_bridge import _gha_branches_match
    return not pats or (bool(default_branches) and all(_gha_branches_match(pats, b) for b in default_branches))

def _load_workflow_on(path: Path) -> Any:
    try:
        parsed = None if (path.is_symlink() or not path.is_file()) else yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return (parsed.get("on") if "on" in parsed else parsed.get(True)) if isinstance(parsed, Mapping) else None

def _uses_pr_ci_branch_filter(repo_root: str | Path | None, req_pr_paths: Sequence[str]) -> bool:
    return any(isinstance(ov := _load_workflow_on(Path(repo_root) / rel), Mapping) and isinstance(pc := ov.get("pull_request"), Mapping) and (pc.get("branches") is not None or pc.get("branches-ignore") is not None) for rel in (req_pr_paths if repo_root is not None else ()))

def _has_push_ci_workflows(repo_root: str | Path | None) -> bool:
    from .p2_gate_bridge import _is_auxiliary_code_mower_workflow_filename
    return repo_root is not None and (wf_dir := Path(repo_root) / ".github" / "workflows").is_dir() and any(path.suffix.lower() in {".yml", ".yaml"} and not _is_auxiliary_code_mower_workflow_filename(path.name) and ((ov := _load_workflow_on(path)) == "push" or (isinstance(ov, list) and "push" in ov) or (isinstance(ov, Mapping) and "push" in ov and (not isinstance(pc := ov["push"], Mapping) or not ("tags" in pc and not ("branches" in pc or "branches-ignore" in pc))))) for path in sorted(wf_dir.iterdir()))


def _discover_pr_ci_workflows(repo_root: str | Path | None, *, unconditional_only: bool = False, return_paths: bool = False, legacy_v1110: bool = False, legacy_ref_strip: bool = False, default_branches: Sequence[str] = ("main",)) -> tuple[str, ...]:
    if repo_root is None:
        return ()
    wf_dir = Path(repo_root) / ".github" / "workflows"
    if not wf_dir.is_dir():
        return ()
    from .p2_gate_bridge import _is_auxiliary_code_mower_workflow_filename
    v1110_skip_prefixes = ("code-mower-", "local-cli-audit", "local-audit-", "dispatch-lanes", "lane-mac-runner", "needs-owner-", "weekly-status", "release", "cloud-dogfood")
    eff_branches: Sequence[str] = () if (legacy_v1110 or legacy_ref_strip) else default_branches
    names: list[str] = []
    for path in sorted(wf_dir.iterdir()):
        if path.is_symlink() or not path.is_file():
            continue
        if legacy_v1110:
            if path.suffix not in {".yml", ".yaml"} or path.name.startswith(v1110_skip_prefixes) or path.stem.endswith(("-audit-labeler", "-clear-stale")):
                continue
        elif legacy_ref_strip:
            stripped_name = re.sub(r"^(.+?\.ya?ml)@.*$", r"\1", path.name, flags=re.IGNORECASE)
            if path.suffix.lower() not in {".yml", ".yaml"} or _is_auxiliary_code_mower_workflow_filename(stripped_name):
                continue
        elif path.suffix.lower() not in {".yml", ".yaml"} or _is_auxiliary_code_mower_workflow_filename(path.name):
            continue
        try:
            parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(parsed, Mapping):
            continue
        on_val = parsed.get("on") if "on" in parsed else parsed.get(True)
        has_pr = on_val == "pull_request" or (isinstance(on_val, list) and "pull_request" in on_val) or (isinstance(on_val, Mapping) and "pull_request" in on_val)
        if not has_pr or (unconditional_only and not _is_unconditional_pr_trigger(on_val, default_branches=eff_branches)):
            continue
        raw_name = parsed.get("name")
        rel_path = f".github/workflows/{path.name}"
        entry = rel_path if return_paths else (raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else rel_path)
        if entry and not any(ord(c) < 32 or ord(c) == 127 for c in entry) and entry not in names:
            names.append(entry)
    return tuple(names)


def _extract_pr_filter_patterns(raw: Any, *, is_path: bool = False) -> tuple[str, ...] | None:
    from .p2_gate_bridge import _normalize_gha_filter_patterns
    items = [raw] if isinstance(raw, str) else raw
    if not isinstance(items, list):
        return None
    try:
        return _normalize_gha_filter_patterns(items, field="paths" if is_path else "branches", is_path=is_path)
    except ValueError:
        return None


def _extract_conditional_pr_descriptor(on_val: Any, *, rel_path: str, default_branches: Sequence[str]) -> tuple[dict[str, Any] | None, bool]:
    if on_val == "pull_request" or (isinstance(on_val, list) and "pull_request" in on_val):
        return None, True
    if not isinstance(on_val, Mapping) or "pull_request" not in on_val:
        return None, True
    if (pr_cfg := on_val["pull_request"]) is None:
        return None, True
    if not isinstance(pr_cfg, Mapping) or (set(pr_cfg) - {"types", "branches", "branches-ignore", "paths", "paths-ignore"}):
        return None, False
    if "types" in pr_cfg:
        raw_types = [pr_cfg["types"]] if isinstance(pr_cfg["types"], str) else pr_cfg["types"]
        if not isinstance(raw_types, list) or not raw_types or any(not isinstance(t, str) or not t.strip() for t in raw_types):
            return None, False
        type_set = {t.strip().lower() for t in raw_types}
        if "synchronize" not in type_set:
            return None, True
        if "opened" not in type_set:
            return None, False
    has_b, has_bi, has_p, has_pi = "branches" in pr_cfg, "branches-ignore" in pr_cfg, "paths" in pr_cfg, "paths-ignore" in pr_cfg
    if (has_b and has_bi) or (has_p and has_pi):
        return None, False
    if not (has_b or has_bi or has_p or has_pi):
        return None, True
    if len(rel_path) > 200 or any(ord(c) < 32 or ord(c) == 127 for c in rel_path):
        return None, False
    desc: dict[str, Any] = {"path": rel_path}
    for src_key, dst_key, is_path in (("branches", "branches", False), ("branches-ignore", "branches_ignore", False), ("paths", "paths", True), ("paths-ignore", "paths_ignore", True)):
        if src_key in pr_cfg:
            if (pats := _extract_pr_filter_patterns(pr_cfg[src_key], is_path=is_path)) is None:
                return None, False
            desc[dst_key] = list(pats)
    if not has_p and not has_pi:
        from .p2_gate_bridge import _gha_branches_match
        if bool(default_branches) and (all(_gha_branches_match(desc["branches"], b) for b in default_branches) if has_b else all(not _gha_branches_match(desc["branches_ignore"], b) for b in default_branches)):
            return None, True
    return desc, True


def _discover_conditional_pr_ci_workflows(repo_root: str | Path | None, *, default_branches: Sequence[str] = ("main",)) -> tuple[tuple[dict[str, Any], ...], bool]:
    if repo_root is None or not (wf_dir := Path(repo_root) / ".github" / "workflows").is_dir():
        return (), True
    from .p2_gate_bridge import _is_auxiliary_code_mower_workflow_filename
    out: list[dict[str, Any]] = []
    complete = True
    for path in sorted(wf_dir.iterdir()):
        if path.is_symlink() or not path.is_file() or path.suffix.lower() not in {".yml", ".yaml"} or _is_auxiliary_code_mower_workflow_filename(path.name):
            continue
        try:
            parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception:
            complete = False
            continue
        if parsed is None:
            continue
        if not isinstance(parsed, Mapping):
            complete = False
            continue
        on_val = parsed.get("on") if "on" in parsed else parsed.get(True)
        desc, ok = _extract_conditional_pr_descriptor(on_val, rel_path=f".github/workflows/{path.name}", default_branches=default_branches)
        if not ok:
            complete = False
        elif desc is not None:
            if len(out) >= 100:
                return (), False
            out.append(desc)
    return tuple(out), complete


def _local_bridge_supports_conditional_ci(root: Path) -> bool:
    import ast
    pkg, bridge, decisions = root / "src" / "code_mower", root / "src" / "code_mower" / "p2_gate_bridge.py", root / "src" / "code_mower" / "decisions.py"
    if any(p.is_symlink() for p in (root / "src", pkg, pkg / "__init__.py", bridge, decisions)) or not (bridge.is_file() and decisions.is_file()):
        return False
    try:
        btree, dtree = ast.parse(bridge.read_text(encoding="utf-8")), ast.parse(decisions.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return False
    has_cap = any(isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_CONDITIONAL_CI_P2_CAP_SUPPORT" for t in n.targets) and isinstance(n.value, ast.Constant) and n.value.value is True for n in btree.body)
    bfuncs = {n.name for n in btree.body if isinstance(n, ast.FunctionDef)}
    dec_fn = next((n for n in dtree.body if isinstance(n, ast.FunctionDef) and n.name == "collect_decision_records_from_comments"), None)
    dec_args = {a.arg for a in (*dec_fn.args.posonlyargs, *dec_fn.args.args, *dec_fn.args.kwonlyargs)} if dec_fn else set()
    return has_cap and {"is_bot_p2_checkin_hold", "evaluate_and_graduate_from_gate", "parse_p2_cap_json", "_matching_conditional_ci_workflows"}.issubset(bfuncs) and "head_sha" in dec_args


def _needs_conditional_ci_runtime(all_pr_paths: Sequence[str], req_pr_paths: Sequence[str], cond_wfs: Sequence[Mapping[str, Any]], cond_complete: bool) -> bool:
    return (not cond_complete) or (bool(cond_wfs) and (bool(req_pr_paths) or len(all_pr_paths) > 1))


def _ref_supports_conditional_ci(ref: str | None) -> bool:
    m = re.fullmatch(r"v(\d+)\.(\d+)(?:\.(\d+))?", ref.strip()) if isinstance(ref, str) else None
    return bool(m) and (int(m.group(1)), int(m.group(2))) >= (2, 3)


def _standalone_runtime_supports_conditional_ci(repo_root: str | Path | None) -> bool:
    if repo_root is None:
        return False
    root = Path(repo_root)
    bridge, pin_path = root / "src" / "code_mower" / "p2_gate_bridge.py", root / "tools" / "code_mower_standalone_pin.env"
    if bridge.is_symlink() or bridge.exists():
        return _local_bridge_supports_conditional_ci(root)
    if pin_path.is_symlink() or pin_path.exists():
        if (root / "tools").is_symlink() or pin_path.is_symlink() or not pin_path.is_file():
            return False
        from .migration import _is_standalone_pin_placeholder, _parse_standalone_pin_ref
        try:
            pin_ref = _parse_standalone_pin_ref(pin_path.read_text(encoding="utf-8"))
        except OSError:
            return False
        if not pin_ref:
            return False
        if not _is_standalone_pin_placeholder(pin_ref):
            return _ref_supports_conditional_ci(pin_ref)
    try:
        tmpl_text = (Path(__file__).resolve().parent / GATE_WORKFLOW_TEMPLATE).read_text(encoding="utf-8")
    except OSError:
        return False
    m = re.search(r'CODE_MOWER_STANDALONE_REF:-([^}"\'\s]+)', tmpl_text)
    return _ref_supports_conditional_ci(m.group(1) if m else "")


def _required_p2_ci_workflows(
    all_pr_ci: Sequence[str],
    unconditional_pr_ci: Sequence[str],
    *,
    repo_inspected: bool = True,
    has_push_ci: bool = False,
    conditional_ci_complete: bool = True,
) -> tuple[str, ...] | None:
    """Return required CI workflow paths for P2 cap: explicit () only for truly zero-CI repos; None when conditional/push-only CI exists or repo was not inspected."""
    if unconditional_pr_ci:
        return tuple(unconditional_pr_ci)
    if all_pr_ci or has_push_ci or not repo_inspected or not conditional_ci_complete:
        return None
    return ()


def _p2_cap_enabled_for_config(config: Mapping[str, Any]) -> bool:
    from .config import effective_blocker_severities_from_config, p2_cap_config_from_config
    if p2_cap_config_from_config(config).p2_round_limit is None:
        return False
    return "P2" in effective_blocker_severities_from_config(config)


def _gate_workflow_entry(
    config: Mapping[str, Any],
    selected_lanes: Mapping[str, Mapping[str, Any]],
    *,
    author_exclusion_json: str,
    owner_label: str = DEFAULT_OWNER_LABEL,
    owner_decision_label: str = "owner-decision",
    owner_sitting_label: str = "owner-sitting",
    owner_login: str = "",
    gate_override_label: str = "gate:override",
    auto_merge_label: str = "code-mower:auto-merge",
    decision_authorities: str = "",
    workflow_run_workflows: Sequence[str] = (),
    required_ci_workflows: Sequence[str] | None = None,
    current_enabled_workflow_run_workflows: Sequence[str] | None = None,
    current_enabled_required_ci_workflows: Sequence[str] | None = None,
    v1110_workflow_run_workflows: Sequence[str] = (),
    v1110_required_ci_workflows: Sequence[str] | None = None,
    legacy_ref_workflow_run_workflows: Sequence[str] | None = None,
    legacy_ref_required_ci_workflows: Sequence[str] | None = None,
    all_pr_ci_paths: Sequence[str] | None = None,
    v1110_all_pr_ci_paths: Sequence[str] | None = None,
    legacy_ref_all_pr_ci_paths: Sequence[str] | None = None,
    ci_discovery_inspected: bool = False,
    has_push_ci: bool = False,
    ci_default_branches: Sequence[str] | None = None,
    conditional_ci_workflows: Sequence[Mapping[str, Any]] | None = None,
    current_enabled_conditional_ci_workflows: Sequence[Mapping[str, Any]] | None = None,
    conditional_ci_complete: bool = True,
    standalone_runtime_supports_conditional_ci: bool = True,
) -> dict[str, Any]:
    from .context_contract import normalize_policy
    from .p2_gate_bridge import p2_cap_json_from_config
    context_policy = normalize_policy(config.get('context'))
    p2_enabled = _p2_cap_enabled_for_config(config)
    gate_lanes = [
        _gate_lane_entry(lane_id, lane)
        for lane_id, lane in selected_lanes.items()
        if lane.get("merge_authority")
    ]
    pr_ci_wfs = tuple(dict.fromkeys(w for w in workflow_run_workflows if w and w != "Code Mower Local CLI Audits")) if p2_enabled else ()
    pr_ci_presence = tuple(dict.fromkeys(w for w in all_pr_ci_paths if w)) if all_pr_ci_paths is not None else pr_ci_wfs
    req_ci_wfs = () if not p2_enabled else (pr_ci_wfs if required_ci_workflows is None else tuple(dict.fromkeys(w for w in required_ci_workflows if w and w != "Code Mower Local CLI Audits")))
    p2_ci_wfs = _required_p2_ci_workflows(pr_ci_presence, req_ci_wfs, repo_inspected=ci_discovery_inspected, has_push_ci=has_push_ci, conditional_ci_complete=conditional_ci_complete) if p2_enabled else ()
    cond_rt_fail_closed = p2_enabled and _needs_conditional_ci_runtime(pr_ci_presence, req_ci_wfs, conditional_ci_workflows or (), conditional_ci_complete) and not standalone_runtime_supports_conditional_ci
    wf_names = list(dict.fromkeys(("Code Mower Local CLI Audits", *pr_ci_wfs)))
    entry: dict[str, Any] = {
        "path": GATE_WORKFLOW_PATH,
        "source": "code-mower-gate-workflow-template",
        "copy_from": GATE_WORKFLOW_TEMPLATE,
        "package_copy_from": GATE_WORKFLOW_TEMPLATE,
        "gate_lanes_json": json.dumps(gate_lanes, separators=(",", ":"), sort_keys=True),
        "p2_cap_json": p2_cap_json_from_config(config, owner_decision_label=owner_decision_label, ci_workflows=p2_ci_wfs, ci_default_branches=ci_default_branches if (p2_enabled and p2_ci_wfs) else None, conditional_ci_workflows=(conditional_ci_workflows or None) if p2_enabled else None, ci_discovery_incomplete=not conditional_ci_complete if p2_enabled else False, fail_closed_limit=cond_rt_fail_closed),
        "p2_cap_enabled": p2_enabled,
        "workflow_run_workflows_yaml": ", ".join(json.dumps(n) for n in wf_names),
        "context_required": 'true' if context_policy and context_policy['required'] else 'false',
        "gate_author_env_assignments": _var_env_assignments(
            [lane.get("authors_env", "") for lane in gate_lanes]
        ),
        "owner_label": owner_label,
        "owner_sitting_label": owner_sitting_label,
        "owner_login": owner_login,
        "gate_override_label": gate_override_label,
        "auto_merge_label": auto_merge_label,
        "decision_authorities": decision_authorities,
        "author_exclusion_json": author_exclusion_json,
    }
    raw_audit = dict(config.get("audit") or {})
    explicit_null_p2_limit = "p2_round_limit" in raw_audit and raw_audit["p2_round_limit"] is None
    raw_audit.pop("blocker_severities", None)
    raw_audit.pop("policy_profile", None)
    if explicit_null_p2_limit:
        raw_audit.pop("p2_round_limit", None)
        entry["p2_round_limit_explicit_null"] = True
    unfiltered_cfg = {**config, "audit": raw_audit}
    if not p2_enabled and current_enabled_workflow_run_workflows is not None:
        cur_pr_ci = tuple(dict.fromkeys(w for w in current_enabled_workflow_run_workflows if w and w != "Code Mower Local CLI Audits"))
        cur_pr_presence = tuple(dict.fromkeys(w for w in all_pr_ci_paths if w)) if all_pr_ci_paths is not None else cur_pr_ci
        cur_req_ci = cur_pr_ci if current_enabled_required_ci_workflows is None else tuple(dict.fromkeys(w for w in current_enabled_required_ci_workflows if w and w != "Code Mower Local CLI Audits"))
        cur_p2_wfs = _required_p2_ci_workflows(cur_pr_presence, cur_req_ci, repo_inspected=ci_discovery_inspected, has_push_ci=has_push_ci, conditional_ci_complete=conditional_ci_complete)
        cur_rt_fc = bool(current_enabled_conditional_ci_workflows) and (bool(cur_p2_wfs) or len(cur_pr_presence) > 1) and not standalone_runtime_supports_conditional_ci
        entry["current_enabled_p2_cap_json"] = p2_cap_json_from_config(unfiltered_cfg, owner_decision_label=owner_decision_label, ci_workflows=cur_p2_wfs, ci_default_branches=ci_default_branches if cur_p2_wfs else None, conditional_ci_workflows=current_enabled_conditional_ci_workflows or None, ci_discovery_incomplete=not conditional_ci_complete, fail_closed_limit=cur_rt_fc)
        entry["current_enabled_workflow_run_workflows_yaml"] = ", ".join(json.dumps(n) for n in dict.fromkeys(("Code Mower Local CLI Audits", *cur_pr_ci)))
    if v1110_workflow_run_workflows is not None:
        v1110_pr_ci = tuple(dict.fromkeys(w for w in v1110_workflow_run_workflows if w and w != "Code Mower Local CLI Audits"))
        v1110_pr_presence = tuple(dict.fromkeys(w for w in v1110_all_pr_ci_paths if w)) if v1110_all_pr_ci_paths is not None else v1110_pr_ci
        v1110_req_ci = v1110_pr_ci if v1110_required_ci_workflows is None else tuple(dict.fromkeys(w for w in v1110_required_ci_workflows if w and w != "Code Mower Local CLI Audits"))
        v1110_p2_json = p2_cap_json_from_config(unfiltered_cfg, owner_decision_label=owner_decision_label, ci_workflows=_required_p2_ci_workflows(v1110_pr_presence, v1110_req_ci, repo_inspected=ci_discovery_inspected))
        v1110_wf_yaml = ", ".join(json.dumps(n) for n in dict.fromkeys(("Code Mower Local CLI Audits", *v1110_pr_ci)))
        if v1110_p2_json != entry["p2_cap_json"] or v1110_wf_yaml != entry["workflow_run_workflows_yaml"]:
            entry["v1110_p2_cap_json"] = v1110_p2_json
            entry["v1110_workflow_run_workflows_yaml"] = v1110_wf_yaml
    if legacy_ref_workflow_run_workflows is not None:
        lref_pr_ci = tuple(dict.fromkeys(w for w in legacy_ref_workflow_run_workflows if w and w != "Code Mower Local CLI Audits"))
        lref_pr_presence = tuple(dict.fromkeys(w for w in legacy_ref_all_pr_ci_paths if w)) if legacy_ref_all_pr_ci_paths is not None else lref_pr_ci
        lref_req_ci = lref_pr_ci if legacy_ref_required_ci_workflows is None else tuple(dict.fromkeys(w for w in legacy_ref_required_ci_workflows if w and w != "Code Mower Local CLI Audits"))
        lref_p2_json = p2_cap_json_from_config(unfiltered_cfg, owner_decision_label=owner_decision_label, ci_workflows=_required_p2_ci_workflows(lref_pr_presence, lref_req_ci, repo_inspected=ci_discovery_inspected))
        lref_wf_yaml = ", ".join(json.dumps(n) for n in dict.fromkeys(("Code Mower Local CLI Audits", *lref_pr_ci)))
        if lref_p2_json != entry["p2_cap_json"] or lref_wf_yaml != entry["workflow_run_workflows_yaml"]:
            entry["legacy_ref_p2_cap_json"] = lref_p2_json
            entry["legacy_ref_workflow_run_workflows_yaml"] = lref_wf_yaml
    return entry


def _running_as_package() -> bool:
    return bool(__package__ and __package__ != "tools")


def _default_package_command() -> str:
    command = sys.argv[0] or "code-mower"
    name = Path(command).name
    if name.endswith(".py"):
        return f"{shlex.quote(sys.executable)} -m code_mower.cli"
    python_suffix = name.removeprefix("python")
    is_python_launcher = name == "python" or (
        name.startswith("python")
        and bool(python_suffix)
        and python_suffix.replace(".", "").isdigit()
    )
    if is_python_launcher or name in {
        "",
        "-c",
        "__main__.py",
        "pytest",
        "py.test",
    }:
        command = "code-mower"
    return shlex.quote(command)


def _resolve_config_path(config_arg: str) -> Path:
    path = Path(config_arg)
    if path.is_file() or config_arg != "code-mower.example.yml":
        return path

    script_path = Path(__file__).resolve()
    candidates = []
    if _running_as_package():
        candidates.append(script_path.parent / "templates" / "code-mower.example.yml")
    else:
        candidates.append(script_path.parents[1] / "code-mower.example.yml")

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return path


def _init_config_error_message(exc: Exception, *, config_arg: str) -> str:
    requested = str(config_arg)
    lines = [
        f"error: {exc}",
        f"Init loaded config {requested!r} from cwd {Path.cwd()}.",
    ]
    if requested == "code-mower.example.yml":
        lines.append(
            "For a fresh repo, run `code-mower init --easy` from the repository "
            "checkout to use the packaged starter config."
        )
    else:
        lines.append(
            "For an existing repo, run from the checkout that contains "
            "code-mower.yml or pass its path explicitly."
        )
    return "\n".join(lines)


def _lane_smoke_tests(
    lane_id: str,
    lane: Mapping[str, Any],
    *,
    package_mode: bool,
) -> tuple[str, ...]:
    driver = lane.get("driver")
    if package_mode and driver in {"local_cli", "hosted_bridge", "api_model", "manual", "saas_event"}:
        return ()
    if driver in {"local_cli", "hosted_bridge", "api_model"}:
        trailer_lane = json.dumps(_trailer_lane_name(lane_id, lane))
        code = f"from tools.lane_configs import load_lane_config; load_lane_config({trailer_lane})"
        return (
            f"{REFERENCE_PYTHON} -c {shlex.quote(code)}",
        )
    if driver == "saas_event":
        adapter = json.dumps(str(lane.get("adapter")))
        code = f"from tools.adapters import load_adapter; load_adapter({adapter})"
        return (
            f"{REFERENCE_PYTHON} -c {shlex.quote(code)}",
        )
    if driver == "manual":
        return ("bash -n tools/post_review.sh",)
    return ()


def _lane_warnings(
    lane_id: str,
    lane: Mapping[str, Any],
    *,
    package_mode: bool,
) -> tuple[str, ...]:
    warnings: list[str] = []
    if lane.get("spend_policy") == "paid":
        warnings.append(f"{lane_id}: paid lane; init dry-run will not trigger a review")
    if lane.get("enabled_by_default") is False:
        warnings.append(f"{lane_id}: opt-in lane selected by profile")
    if lane.get("trigger_policy") == "manual":
        warnings.append(f"{lane_id}: manual trigger policy; installer must not auto-dispatch")
    if "GITHUB_TOKEN" in _token_env_names(lane) and "github-actions[bot]" not in {
        author.strip()
        for author in _default_bot_authors_for_lane(lane_id, lane).split(",")
        if author.strip()
    }:
        warnings.append(
            f"{lane_id}: GITHUB_TOKEN posting comments as github-actions[bot] requires "
            "an explicit *_BOT_AUTHORS repository variable"
        )
    if package_mode:
        driver = lane.get("driver")
        if driver in {"local_cli", "hosted_bridge", "api_model"}:
            warnings.append(
                f"{lane_id}: lane-config smoke deferred until package-relative lane configs are extracted"
            )
        elif driver == "saas_event":
            warnings.append(
                f"{lane_id}: adapter smoke deferred until package-relative adapters are extracted"
            )
        elif driver == "manual":
            warnings.append(
                f"{lane_id}: manual review script smoke deferred until repo-local review scripts are installed"
            )
    return tuple(warnings)


def _repo_root() -> Path:
    if __package__ and __package__ != "tools":
        return Path.cwd()
    return Path(__file__).resolve().parents[1]


def default_auth_config_dir(home_dir: Path | None = None) -> Path:
    return (home_dir or Path.home()) / ".config" / "code-mower"


def default_gemini_auth_path(home_dir: Path | None = None) -> Path:
    return default_auth_config_dir(home_dir) / "gemini.env"


def _shell_export_line(name: str, value: str) -> str:
    return f"export {name}={shlex.quote(value)}"


def _parse_gemini_secret_source(text: str) -> str:
    return code_mower_secrets.parse_secret_file_text(
        text,
        supported_env_names=set(GEMINI_AUTH_ENV_NAMES),
    ).value


def write_gemini_auth_file(
    secret_value: str,
    path: Path | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    value = _parse_gemini_secret_source(secret_value)
    if not value:
        raise ConfigError("Gemini key source was empty or not a supported Gemini key assignment")
    destination = (path or default_gemini_auth_path()).expanduser()
    if destination.is_symlink():
        raise ConfigError(f"{destination} is a symlink; refusing to write secrets through it")
    if destination.exists() and not destination.is_file():
        raise ConfigError(f"{destination} is not a regular file; refusing to write secrets")
    if destination.exists() and not force:
        raise ConfigError(f"{destination} already exists; pass --force to overwrite it")
    parent_existed = destination.parent.exists()
    destination.parent.mkdir(parents=True, exist_ok=True)
    if path is None or not parent_existed:
        destination.parent.chmod(0o700)
    if destination.exists():
        destination.chmod(0o600)
    flags = os.O_WRONLY | os.O_CREAT
    flags |= os.O_TRUNC if force else os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(destination, flags, 0o600)
    except FileExistsError as exc:
        raise ConfigError(f"{destination} already exists; pass --force to overwrite it") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(value + "\n")
    finally:
        if fd != -1:
            os.close(fd)
    destination.chmod(0o600)
    return {
        "mode": "auth",
        "provider": "gemini",
        "path": str(destination),
        "file_env": GEMINI_AUTH_FILE_ENV,
        "shell_export": _shell_export_line(GEMINI_AUTH_FILE_ENV, str(destination)),
    }


def _render_gemini_auth_instructions(path: Path | None = None) -> str:
    destination = (path or default_gemini_auth_path()).expanduser()
    return "\n".join(
        [
            "Code Mower Gemini auth setup",
            f"Credential file: {destination}",
            "",
            "Write the key without putting it in shell history:",
            f"  printf '%s\\n' \"$GEMINI_API_KEY\" | code-mower init auth gemini --from-stdin --path {shlex.quote(str(destination))}",
            "",
            "Then make the file discoverable:",
            f"  {_shell_export_line(GEMINI_AUTH_FILE_ENV, str(destination))}",
            "",
        ]
    )


def _auth_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="code-mower init auth")
    subparsers = parser.add_subparsers(dest="provider", required=True)
    gemini = subparsers.add_parser("gemini")
    gemini.add_argument(
        "--from-stdin",
        action="store_true",
        help="read the Gemini key or GEMINI_API_KEY assignment from stdin",
    )
    gemini.add_argument(
        "--from-env",
        nargs="?",
        const="GEMINI_API_KEY",
        help="read the key from an environment variable, defaulting to GEMINI_API_KEY",
    )
    gemini.add_argument(
        "--path",
        type=Path,
        default=None,
        help="credential file path, defaulting to ~/.config/code-mower/gemini.env",
    )
    gemini.add_argument("--force", action="store_true", help="overwrite an existing file")
    gemini.add_argument("--print-shell", action="store_true", help="print shell export setup")
    gemini.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.provider != "gemini":  # pragma: no cover - argparse guards this.
        raise AssertionError(f"unhandled auth provider: {args.provider}")
    if args.from_stdin and args.from_env:
        print("error: choose either --from-stdin or --from-env", file=sys.stderr)
        return 1
    if not args.from_stdin and not args.from_env:
        text = _render_gemini_auth_instructions(args.path)
        if args.json:
            print(
                json.dumps(
                    {
                        "mode": "auth",
                        "provider": "gemini",
                        "path": str((args.path or default_gemini_auth_path()).expanduser()),
                        "file_env": GEMINI_AUTH_FILE_ENV,
                        "created": False,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            print(text, end="")
        return 0

    if args.from_stdin:
        source_text = sys.stdin.read()
    else:
        env_name = str(args.from_env)
        if env_name not in GEMINI_AUTH_ENV_NAMES:
            print(
                "error: --from-env must be GEMINI_API_KEY or GOOGLE_API_KEY",
                file=sys.stderr,
            )
            return 1
        source_text = os.environ.get(env_name, "")
        if not source_text:
            print(f"error: {env_name} is not set", file=sys.stderr)
            return 1

    try:
        result = write_gemini_auth_file(source_text, args.path, force=args.force)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps({**result, "created": True}, indent=2, sort_keys=True))
    else:
        print(f"Code Mower Gemini auth file written: {result['path']}")
        if args.print_shell:
            print(result["shell_export"])
        else:
            print(f"Set {GEMINI_AUTH_FILE_ENV} for future shells:")
            print(f"  {result['shell_export']}")
    return 0


def _safe_output_path(output_dir: Path, relative_path: str) -> Path:
    path = Path(relative_path)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ConfigError(f"unsafe generated path: {relative_path}")
    destination = output_dir.joinpath(path)
    try:
        destination.resolve().relative_to(output_dir.resolve())
    except ValueError as exc:
        raise ConfigError(f"generated path escapes output directory: {relative_path}") from exc
    return destination


def _placeholder_text(path: str, source: str) -> str:
    return (
        f"# Code Mower generated placeholder for {path}\n"
        f"# Source template: {source}\n"
        "# This reference apply mode writes placeholders only when the source\n"
        "# file is not present in the checkout. The standalone package will\n"
        "# render this file from bundled templates.\n"
    )


def _render_stale_workflow_template(
    text: str,
    *,
    lane: str,
    local_audit_runner_enabled_var: str = "CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED",
    local_review_dispatch: bool = False,
    authors_env: str = "",
    author_exclusion_json: str = '{"enabled":false}',
    decision_authorities: str = "",
) -> str:
    """Render the shared stale-label workflow without requiring Jinja at runtime."""

    display_name = _display_name(lane)
    enabled_var = local_audit_runner_enabled_var or "CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED"
    resolved_authors_env = authors_env.strip() or _authors_env_for_trailer_lane(lane)
    rendered = (
        text.replace("{% raw %}", "")
        .replace("{% endraw %}", "")
        .replace(
            "name: Code Mower Clear Stale Audits",
            f"name: Code Mower {display_name} Clear Stale Audits",
        )
        .replace('default: "devin"', f'default: "{lane}"')
        .replace("github.event.inputs.lane || 'devin'", f"github.event.inputs.lane || '{lane}'")
        .replace("code-mower-clear-stale-devin-", f"code-mower-clear-stale-{lane}-")
        .replace("__LOCAL_AUDIT_RUNNER_ENABLED_VAR__", enabled_var)
        .replace("__AUTHORS_ENV__", resolved_authors_env)
        .replace(
            "__AUTHOR_EXCLUSION_JSON__",
            _yaml_scalar(author_exclusion_json or '{"enabled":false}'),
        )
        .replace("__DECISION_AUTHORITIES__", _yaml_scalar(decision_authorities or ""))
    )
    if local_review_dispatch:
        rendered = rendered.replace(
            "  contents: read\n",
            "  # repository_dispatch after requeue requires contents: write.\n  contents: write\n",
            1,
        ).replace(
            'CLEAR_STALE_LOCAL_REVIEW_DISPATCH_EVENT: ""',
            'CLEAR_STALE_LOCAL_REVIEW_DISPATCH_EVENT: "code-mower-local-review"',
            1,
        )
    return rendered


def _render_workflow_template(text: str, entry: Mapping[str, Any]) -> str:
    """Render lightweight workflow placeholders without requiring Jinja."""

    rendered = text.replace("{% raw %}", "").replace("{% endraw %}", "")
    gate_override_label = entry.get("gate_override_label", "gate:override")
    if gate_override_label is None:
        gate_override_label = "gate:override"
    auto_merge_label = entry.get("auto_merge_label", "code-mower:auto-merge")
    if auto_merge_label is None:
        auto_merge_label = "code-mower:auto-merge"
    replacements = {
        "__ADAPTER__": str(entry.get("adapter") or ""),
        "__AUTHOR_EXCLUSION_JSON__": _yaml_scalar(
            entry.get("author_exclusion_json") or '{"enabled":false}'
        ),
        "__AUTHORS_ENV__": str(entry.get("authors_env") or ""),
        "__BLOCKED_LABEL__": str(entry.get("blocked_label") or ""),
        "__BOT_AUTHORS__": str(entry.get("bot_authors") or ""),
        "__BUILDER_DISPATCH_CRON__": _yaml_scalar(
            entry.get("builder_dispatch_cron") or ""
        ),
        "__BUILDER_DISPATCH_LANES_JSON__": _yaml_scalar(
            entry.get("builder_dispatch_lanes_json") or "[]"
        ),
        "__BUILDER_LANE_ROWS__": str(entry.get("builder_lane_rows") or ""),
        "__BUILDER_LABEL__": str(entry.get("builder_label") or ""),
        "__BUILD_LOOP_MAX_WIP__": str(entry.get("build_loop_max_wip") or "5"),
        "__BUILD_LOOP_OWNER_LABELS_JSON__": _yaml_scalar(
            entry.get("build_loop_owner_labels_json") or "[]"
        ),
        "__BUILD_LOOP_READY_LABEL_YAML__": _yaml_scalar(
            entry.get("build_loop_ready_label") or ""
        ),
        "__BUILD_LOOP_READY_LABEL__": str(entry.get("build_loop_ready_label") or ""),
        "__BUILD_LOOP_TRUSTED_AUTHORS_JSON__": _yaml_scalar(
            entry.get("build_loop_trusted_authors_json") or "[]"
        ),
        "__DISPLAY_NAME__": str(entry.get("display_name") or ""),
        "__DONE_LABEL__": str(entry.get("done_label") or ""),
        "__AGENT_PR_RULES_JSON__": _yaml_scalar(
            entry.get("agent_pr_rules_json") or "[]"
        ),
        "__AGENT_PR_AUTHORS_JSON__": _yaml_scalar(
            entry.get("agent_pr_authors_json") or "{}"
        ),
        "__AGENT_PR_AUDIT_LANES_JSON__": _yaml_scalar(
            entry.get("agent_pr_audit_lanes_json") or "[]"
        ),
        "__AGENT_PR_TRUSTED_AUTHORS_JSON__": _yaml_scalar(
            entry.get("agent_pr_trusted_authors_json") or "{}"
        ),
        "__AGENT_PR_AUTHOR_ENV_ASSIGNMENTS__": str(
            entry.get("agent_pr_author_env_assignments") or ""
        ),
        "__AGENT_PR_CLEAR_STALE_LANES_JSON__": _yaml_scalar(
            entry.get("agent_pr_clear_stale_lanes_json") or "[]"
        ),
        "__AGENT_PR_EXCLUDE_AUTHOR__": str(entry.get("agent_pr_exclude_author") or "true"),
        "__DISPATCH_TOKEN_ENV__": str(entry.get("dispatch_token_env") or "DISPATCH_TOKEN"),
        "__DISPATCH_TOKEN_EXPIRES_VAR__": str(
            entry.get("dispatch_token_expires_var") or "DISPATCH_TOKEN_EXPIRES_AT"
        ),
        "__FIX_ROUND_RULES_JSON__": _yaml_scalar(
            entry.get("fix_round_rules_json") or "[]"
        ),
        "__FIX_ROUND_AUDIT_LANES_JSON__": _yaml_scalar(
            entry.get("fix_round_audit_lanes_json") or "[]"
        ),
        "__GATE_HEALTH_CRON__": _yaml_scalar(entry.get("gate_health_cron") or ""),
        "__GATE_HEALTH_LANES_JSON__": _yaml_scalar(
            entry.get("gate_health_lanes_json") or "[]"
        ),
        "__GATE_HEALTH_AUTHOR_ENV_ASSIGNMENTS__": str(
            entry.get("gate_health_author_env_assignments") or ""
        ),
        "__GATE_HEALTH_MAX_WAIT_MINUTES__": str(
            entry.get("gate_health_max_wait_minutes") or "30"
        ),
        "__GATE_HEALTH_LIVENESS_MINUTES__": str(
            entry.get("gate_health_liveness_minutes") or "45"
        ),
        "__GATE_AUTHOR_ENV_ASSIGNMENTS__": str(
            entry.get("gate_author_env_assignments") or ""
        ),
        "__GATE_LANES_JSON__": _yaml_scalar(entry.get("gate_lanes_json") or "[]"),
        "__P2_CAP_JSON__": _yaml_scalar(entry.get("p2_cap_json") or ""),
        "__CONTEXT_REQUIRED__": _yaml_scalar(entry.get("context_required") or "false"),
        "__GATE_OVERRIDE_LABEL_JSON__": _yaml_scalar(str(gate_override_label)),
        "__AUTO_MERGE_LABEL_JSON__": _yaml_scalar(str(auto_merge_label)),
        "__DECISION_AUTHORITIES__": _yaml_scalar(
            str(entry.get("decision_authorities") or "")
        ),
        "__DECISION_AUTHORITIES_CSV__": str(entry.get("decision_authorities") or ""),
        "__GITHUB_ACTIONS_WORKFLOWS__": str(entry.get("github_actions_workflows") or ""),
        "__LABEL_TOKEN_ENV__": str(entry.get("label_token_env") or ""),
        "__LANE_ID__": str(entry.get("lane_id") or ""),
        "__LOCAL_AUDIT_LABEL_CONTAINS__": str(entry.get("local_audit_label_contains") or ""),
        "__LOCAL_AUDIT_LABEL_MATCH__": str(entry.get("local_audit_label_match") or ""),
        "__LOCAL_AUDIT_LANE_LABELS_JSON__": _yaml_scalar(
            entry.get("local_audit_lane_labels_json") or "{}"
        ),
        "__LOCAL_AUDIT_LANES_JSON__": str(entry.get("local_audit_lanes_json") or "[]"),
        "__LOCAL_AUDIT_LANES_JSON_YAML__": _yaml_scalar(
            entry.get("local_audit_lanes_json") or "[]"
        ),
        "__LOCAL_AUDIT_LEGACY_TRIGGER__": str(entry.get("local_audit_legacy_trigger") or ""),
        "__LOCAL_AUDIT_RUNNER_LABEL__": str(entry.get("local_audit_runner_label") or ""),
        "__LOCAL_AUDIT_RUNNER_LABELS__": str(
            entry.get("local_audit_runner_labels")
            or _local_audit_runner_labels_yaml(
                "",
                str(entry.get("local_audit_runner_label") or LOCAL_AUDIT_RUNNER_LABEL),
            )
        ),
        "__LOCAL_AUDIT_RUNNER_LABEL_YAML__": _yaml_scalar(
            entry.get("local_audit_runner_label") or ""
        ),
        "__LOCAL_AUDIT_RUNNER_LABELS_YAML__": _yaml_scalar(
            entry.get("local_audit_runner_labels_csv") or ""
        ),
        "__LOCAL_AUDIT_RUNNER_ENABLED_VAR__": str(
            entry.get("local_audit_runner_enabled_var")
            or "CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED"
        ),
        "__LOCAL_AUDIT_TOKEN_ENV_ASSIGNMENTS__": str(
            entry.get("local_audit_token_env_assignments") or ""
        ),
        "__LOCAL_AUDIT_RECOMPUTE_GATE_JOB__": str(
            entry.get("local_audit_recompute_gate_job") or ""
        ),
        "__LANE_DISPLAY_NAME__": str(entry.get("lane_display_name") or ""),
        "__NEEDS_LABEL__": str(entry.get("needs_label") or ""),
        "__NEEDS_LABEL_YAML__": _yaml_scalar(entry.get("needs_label") or ""),
        "__NEEDS_OWNER_LABEL__": str(entry.get("needs_owner_label") or ""),
        "__NEEDS_OWNER_LABEL_YAML__": _yaml_scalar(
            entry.get("needs_owner_label") or ""
        ),
        "__LANE_MAC_RUNNER_ALLOWED_CASE__": str(
            entry.get("lane_mac_runner_allowed_case") or ""
        ),
        "__LANE_MAC_RUNNER_BUILDER_LABELS_JSON__": str(
            _shell_literal(entry.get("lane_mac_runner_builder_labels_json") or "{}")
        ),
        "__LANE_MAC_RUNNER_BRANCH_PREFIXES_JSON__": str(
            _shell_literal(entry.get("lane_mac_runner_branch_prefixes_json") or "{}")
        ),
        "__LANE_MAC_RUNNER_PROVENANCE_LABELS_JSON__": str(
            _shell_literal(entry.get("lane_mac_runner_provenance_labels_json") or "{}")
        ),
        "__LANE_MAC_RUNNER_BUILDER_AUTHORS_JSON__": str(
            _shell_literal(entry.get("lane_mac_runner_builder_authors_json") or "{}")
        ),
        "__LANE_MAC_RUNNER_BRANCH_POLICY_JSON__": str(
            _shell_literal(entry.get("lane_mac_runner_branch_policy_json") or "{}")
        ),
        "__LANE_MAC_RUNNER_AUDIT_LABELS_JSON__": str(
            _shell_literal(entry.get("lane_mac_runner_audit_labels_json") or "{}")
        ),
        "__LANE_MAC_RUNNER_BLOCKED_LABELS_JQ__": str(
            _shell_literal(entry.get("lane_mac_runner_blocked_labels_jq") or "false")
        ),
        "__LANE_MAC_RUNNER_CRON__": _yaml_scalar(
            entry.get("lane_mac_runner_cron") or ""
        ),
        "__LANE_MAC_RUNNER_ENABLED_VAR__": str(
            entry.get("lane_mac_runner_enabled_var") or ""
        ),
        "__LANE_MAC_RUNNER_LABELS__": str(entry.get("lane_mac_runner_labels") or ""),
        "__LANE_MAC_RUNNER_LANES_DISPLAY__": str(
            entry.get("lane_mac_runner_lanes_display") or ""
        ),
        "__LANE_MAC_RUNNER_LANES_YAML__": str(
            entry.get("lane_mac_runner_lanes_yaml") or ""
        ),
        "__LANE_MAC_RUNNER_MAX_MINUTES__": str(
            entry.get("lane_mac_runner_max_minutes") or "90"
        ),
        "__LANE_MAC_RUNNER_TIMEOUT_MINUTES__": str(
            entry.get("lane_mac_runner_timeout_minutes") or "105"
        ),
        "__LANE_MAC_RUNNER_OWNER_LABELS_JSON__": str(
            _shell_literal(entry.get("lane_mac_runner_owner_labels_json") or "[]")
        ),
        "__LANE_MAC_RUNNER_TRUSTED_AUTHORS__": str(
            _shell_literal(entry.get("lane_mac_runner_trusted_authors") or "")
        ),
        "__BUILD_LOOP_READY_LABEL_SH__": str(
            _shell_literal(entry.get("build_loop_ready_label") or "")
        ),
        "__NEEDS_OWNER_LABEL_SH__": str(
            _shell_literal(entry.get("needs_owner_label") or "")
        ),
        "__LANE_NAME__": str(entry.get("lane_name") or ""),
        "__OWNER_DECISION_LABEL__": str(entry.get("owner_decision_label") or ""),
        "__OWNER_DECISION_LABEL_YAML__": _yaml_scalar(
            entry.get("owner_decision_label") or ""
        ),
        "__OWNER_SITTING_LABEL__": str(entry.get("owner_sitting_label") or ""),
        "__OWNER_SITTING_LABEL_YAML__": _yaml_scalar(
            entry.get("owner_sitting_label") or ""
        ),
        "__OWNER_LOGIN__": str(entry.get("owner_login") or ""),
        "__OWNER_LOGIN_YAML__": _yaml_scalar(entry.get("owner_login") or ""),
        "__OWNER_BLOCKING_LABELS__": str(
            entry.get("owner_blocking_labels")
            or "`needs-owner`, `owner-decision`, `owner-sitting`"
        ),
        "__GATE_OVERRIDE_LABEL__": str(entry.get("gate_override_label") or ""),
        "__GATE_OVERRIDE_LABEL_YAML__": _yaml_scalar(
            entry.get("gate_override_label") or ""
        ),
        "__PHASE_LABELS__": _yaml_scalar(entry.get("phase_labels") or ""),
        "__READY_LABEL__": _yaml_scalar(entry.get("ready_label") or ""),
        "__REQUIRED_AUDIT_LABELS__": str(entry.get("required_audit_labels") or ""),
        "__REVIEWER_SPEND_PATH__": _yaml_scalar(entry.get("reviewer_spend_path") or ""),
        "__REVIEWER_VALUE_REPORT_PATH__": _yaml_scalar(
            entry.get("reviewer_value_report_path") or ""
        ),
        "__STATUS_ISSUE__": _yaml_scalar(entry.get("status_issue") or ""),
        "__OWNER_LABEL__": _yaml_scalar(
            str(entry.get("owner_label") or DEFAULT_OWNER_LABEL)
        ),
        "__OWNER_SITTING_LABEL_JSON__": _yaml_scalar(
            str(entry.get("owner_sitting_label") or "owner-sitting")
        ),
        "__OWNER_LOGIN_JSON__": _yaml_scalar(str(entry.get("owner_login") or "")),
        "__TRAILER_LANE__": str(entry.get("trailer_lane") or ""),
        "__TRAILER_PREFIX__": str(entry.get("trailer_prefix") or ""),
        "__WEEKLY_STATUS_CRON__": _yaml_scalar(entry.get("weekly_status_cron") or ""),
        "__WORKFLOW_NAME__": str(entry.get("workflow_name") or "Code Mower labeler"),
        "__REUSABLE_REF__": str(entry.get("reusable_ref") or ""), "__LANE_PROFILE__": str(entry.get("lane_profile") or THIN_PROFILE_ID),
        "__POLICY_PROFILE__": str(entry.get("policy_profile") or "team"), "__USE_GITHUB_APP_TOKEN__": str(entry.get("use_github_app_token_yaml") or "true"),
        "__ENABLE_AUTO_MERGE__": str(entry.get("enable_auto_merge_yaml") or "true"), "__AUDIT_BOT_AUTHORS_JSON__": str(entry.get("audit_bot_authors_json") or '"{}"'),
        "__WORKFLOW_RUN_WORKFLOWS__": str(entry.get("workflow_run_workflows_yaml") or '"Code Mower Local CLI Audits"'),
        'workflows: ["Code Mower Local CLI Audits"] # __CODE_MOWER_GATE_WORKFLOW_RUN_WORKFLOWS__': "workflows: [" + str(entry.get("workflow_run_workflows_yaml") or '"Code Mower Local CLI Audits"') + "]",
    }
    for placeholder, value in replacements.items():
        rendered = rendered.replace(placeholder, value)
    if entry.get("source") == "code-mower-gate-workflow-template" and entry.get("p2_cap_enabled") is False:
        rendered = rendered.replace("permissions:\n  actions: read\n  checks: read\n", "permissions:\n  actions: read\n", 1)
    if entry.get("source") == "thin-workflow-template":
        if isinstance(entry.get("rendered_author_lines"), str):
            rendered = rendered.replace(f"      audit_bot_authors_json: {replacements['__AUDIT_BOT_AUTHORS_JSON__']}\n", entry["rendered_author_lines"])
        if isinstance(entry.get("rendered_secrets_block"), str):
            rendered = rendered.replace("    secrets:\n      CODE_MOWER_APP_ID: ${{ secrets.CODE_MOWER_APP_ID }}\n      CODE_MOWER_APP_PRIVATE_KEY: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n      CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CODE_MOWER_GATE_AUTOMERGE_TOKEN }}\n      DISPATCH_TOKEN: ${{ secrets.DISPATCH_TOKEN }}\n", entry["rendered_secrets_block"])
    return rendered


def _workflow_template_needs_render(source: str) -> bool:
    return source in {
        "agent-pr-labeler-workflow-template",
        "builder-dispatch-workflow-template",
        "shared-cleanup-template",
        "code-mower-gate-health-workflow-template",
        "code-mower-gate-workflow-template",
        "fix-round-dispatch-workflow-template",
        "hosted-bridge-workflow-template",
        "lane-mac-runner-script-template",
        "lane-mac-runner-workflow-template",
        "lane-standing-instructions-template",
        "lane-standing-readme-template",
        "owner-notify-workflow-template",
        "self-hosted-local-audit-workflow-template",
        "saas-reviewer-labeler-workflow-template",
        "thin-workflow-template",
        "trailer-comment-labeler-workflow-template",
        "weekly-status-workflow-template",
    }


def _copy_source_candidates(source_root: Path, entry: Mapping[str, Any], path: str) -> tuple[Path, ...]:
    candidates: list[Path] = []
    package_copy_from = entry.get("package_copy_from")
    if entry.get("package_copy_first") and package_copy_from:
        candidates.append(Path(__file__).resolve().parent / str(package_copy_from))
    copy_from_path = entry.get("copy_from_path")
    if copy_from_path:
        candidates.append(Path(str(copy_from_path)).expanduser())
    if not copy_from_path or "copy_from" in entry:
        copy_from = str(entry.get("copy_from", path))
        candidates.append(source_root / copy_from)
    if package_copy_from and not entry.get("package_copy_first"):
        candidates.append(Path(__file__).resolve().parent / str(package_copy_from))
    return tuple(candidates)


def _materialize_generated_file(
    entry: Mapping[str, Any],
    path: str,
    destination: Path,
    *,
    source_root: Path,
) -> MaterializedGeneratedFile:
    if entry.get("source") == "editable-adoption-config" and "config_data" in entry:
        return MaterializedGeneratedFile(
            entry=entry, path=path, destination=destination,
            text=_render_provider_catalog(entry["config_data"]), placeholder=False,
        )
    if entry.get("source") in {"agent-rules-canonical", "thin-reusable-gate-caller", "cloud-audit-ubuntu-workflow"} and isinstance(entry.get("rendered_text"), str):
        return MaterializedGeneratedFile(entry=entry, path=path, destination=destination, text=entry["rendered_text"], placeholder=False)
    source = next(
        (candidate for candidate in _copy_source_candidates(source_root, entry, path) if candidate.is_file()),
        None,
    )
    if source is None:
        return MaterializedGeneratedFile(
            entry=entry,
            path=path,
            destination=destination,
            text=_placeholder_text(path, str(entry["source"])),
            placeholder=True,
        )
    if entry.get("source") == "shared-stale-label-template":
        text = _render_stale_workflow_template(
            source.read_text(encoding="utf-8"),
            lane=str(entry.get("stale_lane") or "devin"),
            local_audit_runner_enabled_var=str(
                entry.get("local_audit_runner_enabled_var")
                or "CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED"
            ),
            local_review_dispatch=bool(entry.get("local_review_dispatch")),
            authors_env=str(entry.get("authors_env") or ""),
            author_exclusion_json=str(entry.get("author_exclusion_json") or '{"enabled":false}'),
            decision_authorities=str(entry.get("decision_authorities") or ""),
        )
    elif _workflow_template_needs_render(str(entry.get("source"))):
        text = _render_workflow_template(source.read_text(encoding="utf-8"), entry)
    else:
        text = source.read_text(encoding="utf-8")
    return MaterializedGeneratedFile(
        entry=entry,
        path=path,
        destination=destination,
        text=text,
        placeholder=False,
    )


def _generated_workflows_for_actionlint(
    files: Sequence[MaterializedGeneratedFile],
) -> tuple[GeneratedWorkflow, ...]:
    return tuple(
        GeneratedWorkflow(path=item.path, text=item.text)
        for item in files
        if is_github_workflow_path(item.path)
    )


def _skipped_actionlint_result(
    workflows: Sequence[GeneratedWorkflow],
    *,
    actionlint_bin: str,
    reason: str,
) -> dict[str, object]:
    workflow_items = tuple(workflows)
    return {
        "status": "skipped",
        "actionlint_bin": actionlint_bin,
        "reason": reason,
        "workflow_count": len(workflow_items),
        "workflows": [workflow.path for workflow in workflow_items],
        "custom_runner_labels": list(custom_self_hosted_runner_labels(workflow_items)),
    }


def _previous_apply_paths(output_dir: Path) -> list[Path]:
    manifest_path = output_dir / APPLY_MANIFEST_FILENAME
    if not manifest_path.exists():
        return []
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []

    paths = [manifest_path, *(output_dir / filename for filename in APPLY_SUMMARY_FILES)]
    generated_files = manifest.get("generated_files", [])
    if isinstance(generated_files, list):
        for entry in generated_files:
            if not isinstance(entry, dict):
                continue
            try:
                paths.append(_safe_output_path(output_dir, str(entry.get("path", ""))))
            except ConfigError:
                continue
    return paths


def _prune_previous_apply(output_dir: Path) -> None:
    previous_paths = _previous_apply_paths(output_dir)
    for path in sorted(previous_paths, key=lambda item: len(item.parts), reverse=True):
        if path.is_file() or path.is_symlink():
            path.unlink()

    generated_parents: set[Path] = set()
    for path in previous_paths:
        parent = path.parent
        while parent != output_dir and output_dir in parent.parents:
            generated_parents.add(parent)
            parent = parent.parent

    for directory in sorted(generated_parents, key=lambda item: len(item.parts), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass


def apply_init_plan(
    plan: RenderedPlan,
    output_dir: Path,
    *,
    source_root: Path | None = None,
    actionlint_bin: str | None = None,
) -> dict[str, Any]:
    source_root = (source_root or _repo_root()).resolve()
    resolved_output_dir = output_dir.resolve()
    if resolved_output_dir == source_root:
        raise ConfigError(
            "refusing to write generated output into the source root; "
            "choose a dedicated --output-dir such as .code-mower.generated"
        )

    generated_destinations: list[tuple[dict[str, Any], str, Path]] = []
    for entry in plan.data["generated_files"]:
        path = str(entry["path"])
        generated_destinations.append((entry, path, _safe_output_path(output_dir, path)))

    materialized = [
        _materialize_generated_file(
            entry,
            path,
            destination,
            source_root=source_root,
        )
        for entry, path, destination in generated_destinations
    ]
    actionlint_result: Mapping[str, object] | None = None
    if actionlint_bin:
        workflows_for_lint = _generated_workflows_for_actionlint(materialized)
        try:
            lint_result = run_actionlint_on_workflows(
                workflows_for_lint,
                actionlint_bin=actionlint_bin,
            )
        except WorkflowLintUnavailable as exc:
            actionlint_result = _skipped_actionlint_result(
                workflows_for_lint,
                actionlint_bin=actionlint_bin,
                reason=str(exc),
            )
        except WorkflowLintError as exc:
            raise ConfigError(str(exc)) from exc
        else:
            actionlint_result = {"status": "passed", **lint_result.as_dict()}

    output_dir.mkdir(parents=True, exist_ok=True)
    _prune_previous_apply(output_dir)
    written_files: list[str] = []
    placeholder_files: list[str] = []

    manifest_path = output_dir / APPLY_MANIFEST_FILENAME
    manifest_path.write_text(json.dumps(plan.data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    written_files.append(str(manifest_path))

    summary_files = {
        "labels.txt": "\n".join(plan.data["labels"]) + "\n",
        "required-secrets.txt": "\n".join(plan.data["required_secrets"]) + "\n",
        "required-variables.txt": "\n".join(plan.data["required_variables"]) + "\n",
        "smoke-tests.sh": "#!/usr/bin/env bash\nset -euo pipefail\n\n"
        + "\n".join(plan.data["smoke_tests"])
        + "\n",
    }
    for filename, text in summary_files.items():
        destination = output_dir / filename
        destination.write_text(text, encoding="utf-8")
        if filename.endswith(".sh"):
            destination.chmod(0o755)
        written_files.append(str(destination))

    for item in materialized:
        item.destination.parent.mkdir(parents=True, exist_ok=True)
        item.destination.write_text(item.text, encoding="utf-8")
        if item.placeholder:
            placeholder_files.append(str(item.destination))
        if item.entry.get("mode") == "0755":
            item.destination.chmod(0o755)
        written_files.append(str(item.destination))

    result: dict[str, Any] = {
        "mode": "apply",
        "output_dir": str(output_dir),
        "written_files": written_files,
        "placeholder_files": placeholder_files,
        "warnings": list(plan.data.get("warnings") or ()),
    }
    if actionlint_result is not None:
        result["actionlint"] = actionlint_result
    return result


def ensure_github_labels(
    labels: Sequence[str],
    *,
    repo: str | None = None,
    gh_bin: str = "gh",
    color: str = "ededed",
) -> dict[str, Any]:
    unique_labels = sorted({label for label in labels if label})
    if not unique_labels:
        return {
            "status": "skipped",
            "reason": "no labels requested",
            "repo": repo or "",
            "requested": [],
            "created": [],
        }
    if shutil.which(gh_bin) is None and not Path(gh_bin).expanduser().is_file():
        return {
            "status": "skipped",
            "reason": f"{gh_bin} executable not found",
            "repo": repo or "",
            "requested": unique_labels,
            "created": [],
        }

    repo_args = ["--repo", repo] if repo else []
    try:
        existing_result = subprocess.run(
            [
                gh_bin,
                "label",
                "list",
                *repo_args,
                "--limit",
                "1000",
                "--json",
                "name",
                "-q",
                ".[].name",
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        return {
            "status": "failed",
            "reason": (exc.stderr or exc.stdout or str(exc)).strip(),
            "repo": repo or "",
            "requested": unique_labels,
            "created": [],
        }

    existing = {line.strip() for line in existing_result.stdout.splitlines() if line.strip()}
    created: list[str] = []
    failed: list[dict[str, str]] = []
    for label in unique_labels:
        if label in existing:
            continue
        try:
            subprocess.run(
                [
                    gh_bin,
                    "label",
                    "create",
                    label,
                    *repo_args,
                    "--color",
                    color,
                    "--description",
                    "Code Mower generated label",
                ],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            failed.append(
                {
                    "label": label,
                    "reason": (exc.stderr or exc.stdout or str(exc)).strip(),
                }
            )
            continue
        created.append(label)

    return {
        "status": "failed" if failed else "passed",
        "repo": repo or "",
        "requested": unique_labels,
        "created": created,
        "existing": sorted(existing.intersection(unique_labels)),
        "failed": failed,
    }


EXAMPLE_JIRA_TRACKER_CONFIG: dict[str, Any] = {
    "kind": "jira_cloud",
    "jira_cloud": {
        "site_url": "https://example.atlassian.net",
        "cloud_id": "11111111-2222-3333-4444-555555555555",
        "project_id": "10001",
        "project_key": "ABC",
        "issue_type_id": "10001",
        "jql": "project = 10001 ORDER BY updated DESC",
        "status_category_map": {
            "new": ["10000"],
            "in_progress": ["10001"],
            "review": ["10004"],
            "blocked": ["10002"],
            "done": ["10003"],
        },
        "field_mappings": {
            "lifecycle_category": "status",
        },
        "sync": {
            "trusted_pr_authors": [],
        },
        "mutations": {
            "writes_enabled": False,
            "allowed_operations": [
                "assign",
                "transition",
                "comment",
                "link",
            ],
            "transitions": {
                "in_progress": "31",
                "review": "51",
            },
        },
    },
}


def config_with_jira_tracker(config: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of config with example Jira Cloud tracker configuration if omitted."""
    data = dict(config)
    existing_tracker = data.get("tracker")
    if isinstance(existing_tracker, Mapping) and existing_tracker.get("kind") == "jira_cloud":
        return data
    data["tracker"] = copy.deepcopy(EXAMPLE_JIRA_TRACKER_CONFIG)
    return data


def config_with_github_tracker(config: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy using the default GitHub issue queue."""
    data = dict(config)
    data.pop("tracker", None)
    return data


PACKAGED_STARTER_CONFIG_NAME = "code-mower.example.yml"


def config_source_kind(config_path: str) -> str:
    """Basename heuristic for direct plan renders.

    `main` instead classifies from resolution context (packaged fallback
    versus a file the user supplied) and passes the explicit result via
    `render_init_plan(source_kind=...)`, so an explicitly supplied local
    file named like the starter is never misclassified.
    """

    if Path(config_path).name == PACKAGED_STARTER_CONFIG_NAME:
        return "packaged_starter"
    return "explicit_repository_config"


def root_adoption_config_present(repo_root: str | Path | None = None) -> bool:
    """Check whether a root code-mower.yml exists without changing config selection."""

    root = Path(repo_root) if repo_root is not None else Path.cwd()
    try:
        return (root / ADOPTION_CONFIG_PATH).is_file()
    except OSError:
        return False


def setup_drift_next_step(*, profile_id: str) -> str:
    """Exact next step when a root config exists but the packaged starter was selected."""

    quoted_profile = shlex.quote(profile_id)
    return (
        "root code-mower.yml exists but the packaged starter config was selected; "
        f"rerun with `code-mower init code-mower.yml --profile {quoted_profile} --dry-run` "
        "to preview the repository config, then stage the upgrade with "
        f"`code-mower init code-mower.yml --profile {quoted_profile} --apply "
        f"--output-dir {DEFAULT_APPLY_OUTPUT_DIR}`; compare with "
        "`code-mower migration setup-drift --repo-path .` "
        "(see docs/upgrade-existing-repo.md)"
    )


def implicit_starter_apply_error(*, profile_id: str, output_dir: str) -> str:
    """Explain how to stage either safe config source after refusing ambiguity."""

    quoted_profile = shlex.quote(profile_id)
    quoted_output_dir = shlex.quote(output_dir)
    repository_command = (
        f"code-mower init {ADOPTION_CONFIG_PATH} --profile {quoted_profile} --apply "
        f"--output-dir {quoted_output_dir}"
    )
    starter_command = (
        f"code-mower init --packaged-starter --profile {quoted_profile} --apply "
        f"--output-dir {quoted_output_dir}"
    )
    return (
        f"root {ADOPTION_CONFIG_PATH} exists; refusing to apply the packaged starter "
        "without an explicit selection. Preserve the repository configuration with "
        f"`{repository_command}`, or explicitly select the packaged starter with "
        f"`{starter_command}`"
    )


def _default_thin_reusable_ref() -> str:
    from . import __version__
    m = re.match(r"^(\d+\.\d+\.\d+)", str(__version__).strip())
    return code_mower_agent_rules.validate_reusable_ref(f"v{m.group(1)}" if m else "v1.8.0")


def _is_code_mower_gate_file(path: Path) -> bool:
    if not (path.is_symlink() or path.is_file()):
        return False
    try:
        t = "" if path.is_symlink() else path.read_text(encoding="utf-8")
        return path.is_symlink() or code_mower_agent_rules.detect_thin_gate_caller(t) is not None or "code-mower/gate" in t or "CODE_MOWER_GATE_LANES_JSON" in t
    except (OSError, UnicodeDecodeError, ValueError):
        return True
def _ensure_thin_profile_in_config(config: Mapping[str, Any]) -> tuple[Mapping[str, Any], bool]:
    profiles, lanes = config.get("profiles"), config.get("lanes")
    if (isinstance(profiles, Mapping) and THIN_PROFILE_ID in profiles) or not isinstance(lanes, Mapping):
        return config, False
    raw_rec = profiles["recommended"].get("lanes") if isinstance(profiles, Mapping) and isinstance(profiles.get("recommended"), Mapping) else None
    thin_lanes = ([str(lid) for lid in raw_rec if str(lid) in lanes] if isinstance(raw_rec, list) else []) or [str(lid) for lid, ln in lanes.items() if isinstance(ln, Mapping) and ln.get("merge_authority")]
    return ({**dict(config), "profiles": {**(dict(profiles) if isinstance(profiles, Mapping) else {}), THIN_PROFILE_ID: {"description": "Minimal 1-file reusable workflow + Hosted Cloud Gate onboarding profile.", "lanes": thin_lanes}}}, True) if thin_lanes else (config, False)


def _minimal_thin_config(config: Mapping[str, Any], profile: InitProfile, selected_lanes: Mapping[str, Mapping[str, Any]], *, policy_profile_name: str, decision_authority_list: Sequence[str]) -> dict[str, Any]:
    raw_audit, raw_owner = (config.get("audit") if isinstance(config.get("audit"), Mapping) else {}), (config.get("owner_surface") if isinstance(config.get("owner_surface"), Mapping) else {})
    return {"version": 1, "project": copy.deepcopy(dict(config["project"])), "repositories": copy.deepcopy(list(config["repositories"])), "audit": {"policy_profile": policy_profile_name, "max_diff_bytes": str(raw_audit.get("max_diff_bytes") or "180000"), "max_diff_hard_limit_bytes": str(raw_audit.get("max_diff_hard_limit_bytes") or "1500000")}, "owner_surface": {k: raw_owner[k] if k in raw_owner else OWNER_SURFACE_DEFAULTS[k] for k in ("owner_login", "needs_owner_label", "owner_sitting_label", "gate_override_label", "auto_merge_label")}, "decisions": {"authorities": list(decision_authority_list)}, "merge_authority_excludes_author": bool(config.get("merge_authority_excludes_author", True)), **({k: copy.deepcopy(config[k]) for k in ("builder_identity", "gate", "tracker", "context", "publication", "session_defaults") if config.get(k) is not None and (k != "builder_identity" or isinstance(config[k], Mapping))}), "lanes": {lid: {k: copy.deepcopy(v) for k, v in selected_lanes[lid].items() if k != "review_hygiene"} for lid in profile.lanes}, "profiles": {profile.profile_id: {"description": profile.description, "lanes": list(profile.lanes)}}}


def _detect_existing_reusable_gate(repo_root: str | Path | None) -> dict[str, Any] | None:
    try:
        return code_mower_agent_rules.detect_thin_gate_caller_in_repo(repo_root)
    except ValueError as exc:
        raise ConfigError(str(exc)) from None


def _resolve_effective_profile_id(
    config: Mapping[str, Any],
    profile_id: str | None,
    detected_gate: Mapping[str, Any] | None,
) -> str:
    if profile_id is not None:
        return profile_id
    if detected_gate is not None and detected_gate.get("invalid_lane_profile"):
        raise ConfigError(
            "existing thin gate workflow has an invalid lane_profile input; "
            "pass --profile explicitly or reconcile manually"
        )
    detected_profile = detected_gate.get("lane_profile") if detected_gate is not None else None
    raw_profiles = config.get("profiles")
    if isinstance(detected_profile, str):
        if isinstance(raw_profiles, Mapping) and detected_profile in raw_profiles:
            return detected_profile
        raise ConfigError(
            f"existing thin gate workflow references lane_profile {detected_profile!r}, "
            "which is not defined in code-mower.yml; pass --profile explicitly or restore the profile"
        )
    return "recommended"


def _append_cloud_audit_ubuntu(config: Mapping[str, Any], selected_lanes: Mapping[str, Mapping[str, Any]], workflows: list[dict[str, str]], workflow_targets: set[str], generated_files: list[dict[str, Any]], generated_paths: set[str], required_secrets: set[str], required_variables: set[str], include_publication_support: bool, package_spec: str | None = None, profile_id: str = "") -> None:
    from . import cloud_audit_lane
    scoped_cfg = {**dict(config), "lanes": dict(selected_lanes)}
    discovered, _ = cloud_audit_lane._discover_config_cloud_lanes(scoped_cfg, profile_id=profile_id)
    if not discovered:
        raise ConfigError("selected profile has no enabled merge-authority codex/claude lanes for --cloud-audit-ubuntu")
    try:
        entry = cloud_audit_lane.cloud_audit_workflow_entry(scoped_cfg, lanes=tuple(discovered), package_spec=package_spec, profile_id=profile_id)
    except ValueError as exc:
        raise ConfigError(str(exc)) from None
    if (path := str(entry["path"])) not in generated_paths:
        generated_paths.add(path)
        workflow_targets.add(path)
        generated_files.append(entry)
        workflows.append({"lane": "cloud-audit-ubuntu", "driver": "cloud_ubuntu", "target": path})
    required_variables.add(str(entry["enabled_var"]))
    required_secrets.update(str(s) for s in entry["required_secrets"])
    if AUDIT_PUBLICATION_WORKFLOW_PATH not in generated_paths:
        generated_paths.add(AUDIT_PUBLICATION_WORKFLOW_PATH)
        workflow_targets.add(AUDIT_PUBLICATION_WORKFLOW_PATH)
        workflows.append({"lane": "local-audit-publication", "driver": "local_cli", "target": AUDIT_PUBLICATION_WORKFLOW_PATH})
        generated_files.append({"path": AUDIT_PUBLICATION_WORKFLOW_PATH, "source": "local-audit-publication-workflow-template", "copy_from": "templates/workflows/local-audit-publication.yml.j2", "package_copy_from": "templates/workflows/local-audit-publication.yml.j2"})
    if include_publication_support and "tools/audit_publication.py" not in generated_paths:
        generated_paths.add("tools/audit_publication.py")
        generated_files.append({"path": "tools/audit_publication.py", "source": "product-support-helper", "package_copy_from": "audit_publication.py", "package_copy_first": True, "mode": "0644"})


def render_init_plan(
    config: Mapping[str, Any],
    profile_id: str | None = None,
    config_path: str = "code-mower.example.yml",
    *,
    package_mode: bool | None = None,
    package_command: str | None = None,
    add_repositories: tuple[str, ...] = (),
    builders: tuple[str, ...] = (),
    builder_mention_overrides: Mapping[str, str] | None = None,
    repo_root: str | Path | None = None,
    source_kind: str | None = None,
    participants: tuple[str, ...] | None = None,
    transport_selection: tuple[str, str] | None = None,
    tracker: str | None = None,
    context_connection: str | None = None,
    context_required: bool | None = None,
    without_context: bool = False,
    graphify: bool = False,
    include_agent_rules: bool = True,
    reusable_gate_ref: str | None = None,
    use_github_app_token: bool | str | None = None,
    cloud_audit_ubuntu: bool = False,
    cloud_package_spec: str | None = None,
) -> RenderedPlan:
    detected_gate = _detect_existing_reusable_gate(repo_root)
    profile_id = _resolve_effective_profile_id(config, profile_id, detected_gate)
    thin_profile_synthesized = False
    if profile_id == THIN_PROFILE_ID:
        config, thin_profile_synthesized = _ensure_thin_profile_in_config(config)
    if (
        use_github_app_token not in (None, False)
        and profile_id != THIN_PROFILE_ID
        and reusable_gate_ref is None
        and detected_gate is None
    ):
        raise ConfigError("--use-github-app-token requires --reusable-gate-ref")
    if reusable_gate_ref is not None:
        try:
            code_mower_agent_rules.validate_reusable_ref(reusable_gate_ref)
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
    explicit_builders = bool(builders)
    if not builders:
        owner = config.get("owner_surface")
        if isinstance(owner, Mapping) and "lane_runner_builders" in owner:
            configured_builders = owner["lane_runner_builders"]
            if (not isinstance(configured_builders, list) or not configured_builders
                    or any(not isinstance(item, str) or item not in MAC_RUNNER_BUILDER_LANES
                           for item in configured_builders)
                    or len(set(configured_builders)) != len(configured_builders)):
                raise ConfigError("owner_surface.lane_runner_builders must select unique local builder lanes")
            builders = tuple(configured_builders)
    if without_context and (context_connection is not None or context_required is not None):
        raise ConfigError('--without-context cannot be combined with a context selection')
    context_changed = without_context or context_connection is not None or context_required is not None
    if context_changed:
        from .context_contract import ContextError, normalize_policy
        try:
            config = dict(config)
            if without_context:
                config.pop('context', None)
            else:
                policy = normalize_policy(config.get('context'))
                if policy is None:
                    if context_connection is None:
                        raise ConfigError('select --context-connection before choosing required or optional context')
                    policy = {'schema': 'code_mower.contextPolicy.v1', 'policy_version': 'v1', 'required': False}
                if context_connection is not None:
                    policy = {**policy, 'connection': context_connection}
                if context_required is not None:
                    policy = {**policy, 'required': context_required}
                config['context'] = normalize_policy(policy)
        except ContextError as exc:
            raise ConfigError(str(exc)) from None
    previous_profile_lanes: tuple[str, ...] = ()
    if participants is not None:
        previous_profile_lanes = _profile(config, profile_id).lanes
        config = code_mower_participants.config_with_participants(
            config, participants, profile=profile_id,
        )
        participants = code_mower_participants.configured_participants(config)
    if transport_selection is not None:
        # A transport switch replaces one product's transport only, so every
        # other participant and profile lane stays exactly as configured.
        config = code_mower_participants.config_with_transport(
            config, transport_selection[0], transport_selection[1], profile=profile_id,
        )
    if tracker == "jira_cloud":
        config = config_with_jira_tracker(config)
    elif tracker == "github":
        config = config_with_github_tracker(config)
    issues = validate_config(config)
    if issues:
        raise ConfigError(f"invalid Code Mower config:\n{_format_issues(issues)}")

    pre_normalized_config = config
    from .provider_capabilities import normalize_config
    config = normalize_config(config)
    profile = _profile(config, profile_id)
    lanes: Mapping[str, Mapping[str, Any]] = config["lanes"]
    selected_lanes = {lane_id: lanes[lane_id] for lane_id in profile.lanes}

    from .role_eligibility import PRODUCTS, decide_role, require_role
    builder_eligibility = {}
    for builder in builders:
        if builder in PRODUCTS:
            decision = decide_role(
                builder, "builder", config=config, bounded=True,
                transport=code_mower_participants.configured_transports(config).get(builder),
            )
            require_role(decision)
            builder_eligibility[builder] = decision

    labels: list[str] = []
    workflows: list[dict[str, str]] = []
    generated_files: list[dict[str, Any]] = []
    workflow_targets: set[str] = set()
    generated_paths: set[str] = set()
    required_secrets: set[str] = set()
    required_variables: set[str] = set()
    quoted_config_path = shlex.quote(config_path)
    quoted_profile_id = shlex.quote(profile.profile_id)
    if package_mode is None:
        package_mode = _running_as_package()
    smoke_command_prefix = (
        shlex.quote(package_command)
        if package_mode and package_command
        else _default_package_command()
        if package_mode
        else f"{REFERENCE_PYTHON} tools/code_mower"
    )
    add_repo_args = " ".join(
        f"--add-repo {shlex.quote(slug)}" for slug in add_repositories
    )
    add_repo_suffix = f" {add_repo_args}" if add_repo_args else ""
    smoke_tests: list[str] = [
        (
            f"{smoke_command_prefix} config validate {quoted_config_path}"
            if package_mode
            else f"{smoke_command_prefix}_config.py {quoted_config_path} --validate-only"
        ),
        (
            f"{smoke_command_prefix} init {quoted_config_path} --profile "
            f"{quoted_profile_id}{add_repo_suffix} --dry-run --json"
            if package_mode
            else f"{smoke_command_prefix}_init.py {quoted_config_path} --profile "
            f"{quoted_profile_id}{add_repo_suffix} --dry-run --json"
        ),
    ]
    warnings: list[str] = []
    selection_changes: dict[str, Any] | None = None
    if participants is not None:
        removed_lanes = [lane for lane in previous_profile_lanes if lane not in profile.lanes]
        removed_authorities = [lane for lane in removed_lanes if lanes[lane].get("merge_authority")]
        selection_changes = {
            "participants": list(participants),
            "review_lanes_added": [lane for lane in profile.lanes if lane not in previous_profile_lanes],
            "review_lanes_removed": removed_lanes,
            "merge_authority_lanes_removed": removed_authorities,
        }
        for lane in removed_lanes:
            role = "merge-authority reviewer" if lane in removed_authorities else "reviewer"
            warnings.append(
                f"Participant selection removes {role} {lane} from profile {profile_id}. "
                "Its lane settings are retained, but generated workflows and gate requirements "
                "will no longer include it. Review this removal before installing generated files."
            )
    merge_authority_lanes: list[str] = []
    informational_lanes: list[str] = []
    owner_surface = _owner_surface_config(config)
    decision_authority_list = code_mower_decisions.decision_authorities_from_config(config)
    decision_authorities = ",".join(decision_authority_list)
    author_exclusion_json = _author_exclusion_json(config, selected_lanes)
    author_exclusion = json.loads(author_exclusion_json)
    audit_rearm_entries = _audit_rearm_entries(selected_lanes)
    agent_pr_rules = _agent_pr_label_rules(config, author_exclusion)
    agent_pr_authors = _agent_pr_authors_map(config)
    effective_mention_overrides = {**_builder_mention_overrides(",".join(builders)), **(builder_mention_overrides or {})}
    fix_round_rules = _fix_round_rules(config, author_exclusion, mention_overrides=effective_mention_overrides)
    builder_entries = _builder_dispatch_lane_entries(
        builders,
        audit_rearm_entries,
        author_exclusion,
        fix_round_rules,
        mention_overrides=effective_mention_overrides,
    )
    warnings.extend(
        _builder_identity_rule_warnings(
            author_exclusion,
            [*agent_pr_rules, *fix_round_rules],
        )
    )

    resolved_source_kind = source_kind or config_source_kind(config_path)
    is_thin_profile = profile.profile_id == THIN_PROFILE_ID
    from .policy_profiles import policy_profile_from_config
    try:
        policy_profile_name = policy_profile_from_config(config).name
    except ValueError as exc:
        raise ConfigError(str(exc)) from None

    if ADOPTION_CONFIG_PATH not in generated_paths:
        generated_paths.add(ADOPTION_CONFIG_PATH)
        adoption_config_entry: dict[str, Any] = {
            "path": ADOPTION_CONFIG_PATH,
            "source": "editable-adoption-config",
            "copy_from_path": str(Path(config_path).expanduser().resolve()),
        }
        if Path(config_path).name == "code-mower.example.yml":
            adoption_config_entry["package_copy_from"] = "templates/code-mower.example.yml"
        if is_thin_profile and resolved_source_kind == "packaged_starter":
            adoption_config_entry["config_data"] = _minimal_thin_config(
                config, profile, selected_lanes, policy_profile_name=policy_profile_name, decision_authority_list=decision_authority_list,
            )
        elif thin_profile_synthesized:
            adoption_config_entry["config_data"] = pre_normalized_config
        elif participants is not None or transport_selection is not None or tracker is not None or context_changed:
            adoption_config_entry["config_data"] = config
        generated_files.append(adoption_config_entry)

    if is_thin_profile:
        if explicit_builders:
            raise ConfigError("--builders is not supported with --profile thin; use --profile recommended for builder-loop workflows")
        for lane_id, lane in selected_lanes.items():
            labels.extend(str(_labels_for(lane)[k]) for k in ("needs", "done", "blocked"))
            (merge_authority_lanes if lane.get("merge_authority") else informational_lanes if lane.get("informational") else []).append(lane_id)
        if not merge_authority_lanes:
            raise ConfigError(f"profile {profile.profile_id!r} requires at least one merge-authority lane")
        labels.extend(lbl for lbl in (owner_surface["needs_owner_label"], owner_surface["owner_decision_label"], owner_surface["owner_sitting_label"], owner_surface["gate_override_label"], owner_surface["auto_merge_label"], *_builder_labels_by_lane(author_exclusion).values()) if lbl)
        for rel in code_mower_agent_rules.GATE_WORKFLOW_RELPATHS if repo_root is not None else ():
            if _is_code_mower_gate_file(Path(repo_root) / rel):
                raise ConfigError(f"existing {rel} conflicts with thin {THIN_WORKFLOW_PATH}; remove {rel} first so only one workflow publishes code-mower/gate")
        for thin_rel in code_mower_agent_rules.THIN_WORKFLOW_RELPATHS if repo_root is not None else ():
            tp = Path(repo_root) / thin_rel
            if not (tp.is_symlink() or tp.is_file()):
                continue
            if thin_rel != THIN_WORKFLOW_PATH or tp.is_symlink():
                raise ConfigError(f"existing {thin_rel} conflicts with thin {THIN_WORKFLOW_PATH}; move or remove it before using --profile thin")
            try:
                is_known = code_mower_agent_rules.detect_thin_gate_caller(tp.read_text(encoding="utf-8")) is not None
            except (OSError, UnicodeDecodeError, ValueError):
                is_known = False
            if not is_known:
                raise ConfigError(f"existing {thin_rel} is not a recognized Code Mower thin gate caller; move or reconcile it before using --profile thin")
        if detected_gate is not None:
            for flag, label in (("invalid_secrets", "secrets configuration"), ("invalid_author_inputs", "audit author inputs"), ("invalid_workflow_run_workflows", "on: trigger configuration"), ("invalid_job_if", "job if: condition"), ("invalid_permissions", "permissions"), ("invalid_policy_profile", "policy_profile input")):
                if detected_gate.get(flag):
                    raise ConfigError(f"existing thin gate workflow has unsupported {label}; reconcile manually")
            if isinstance(det_pol := detected_gate.get("policy_profile"), str) and det_pol != policy_profile_name:
                raise ConfigError(f"existing thin gate workflow specifies policy_profile {det_pol!r}, differing from code-mower.yml ({policy_profile_name!r}); update audit.policy_profile or reconcile manually")
            if detected_gate.get("job_if") and detected_gate["job_if"] != code_mower_agent_rules._STD_GATE_JOB_IF_SIMPLE:
                raise ConfigError("existing thin gate workflow uses a narrow issue_comment guard that filters out audit verdict edits/deletions; update it to the broad PR issue_comment guard or regenerate with --profile thin")
        def_ref = _default_thin_reusable_ref()
        eff_ref = reusable_gate_ref or (str(detected_gate["reusable_gate_ref"]) if detected_gate else ("v1.15.0" if cloud_audit_ubuntu and (m := re.fullmatch(r"v(\d+)\.(\d+)(?:\.(\d+))?", def_ref)) and (int(m.group(1)), int(m.group(2))) < (1, 15) else def_ref))
        eff_app, eff_am = (use_github_app_token if use_github_app_token is not None else (detected_gate["use_github_app_token"] if detected_gate else True)), (detected_gate["enable_auto_merge"] if detected_gate else True)
        gate_author_vars = tuple(dict.fromkeys(_authors_env_for_lane(lid, ln) for lid, ln in selected_lanes.items() if ln.get("merge_authority") and _authors_env_for_lane(lid, ln)))
        thin_p2_enabled = _p2_cap_enabled_for_config(config)
        thin_default_branches = _default_branches_from_config(config)
        thin_cur_ci_wfs = _discover_pr_ci_workflows(repo_root)
        thin_cur_ci_paths = _discover_pr_ci_workflows(repo_root, return_paths=True)
        thin_req_ci_wfs = _discover_pr_ci_workflows(repo_root, unconditional_only=True, return_paths=True, default_branches=thin_default_branches)
        thin_cond_wfs, thin_cond_ok = _discover_conditional_pr_ci_workflows(repo_root, default_branches=thin_default_branches)
        thin_legacy_ci_wfs = _discover_pr_ci_workflows(repo_root, legacy_v1110=True)
        thin_ci_wfs = thin_cur_ci_wfs if thin_p2_enabled else ()
        wf_runs = _reconcile_thin_workflow_run_workflows(
            detected_gate.get("workflow_run_workflows") if detected_gate else None,
            cur_ci_wfs=thin_cur_ci_wfs,
            legacy_ci_wfs=thin_legacy_ci_wfs,
            target_ci_wfs=thin_ci_wfs,
        )
        preserved_secrets, preserved_authors = (detected_gate.get("secrets"), detected_gate.get("author_inputs")) if detected_gate is not None else (None, None)
        fill_default_app = use_github_app_token not in (None, False) or detected_gate is None
        try:
            pinned_ref, v_app, v_am = code_mower_agent_rules.validate_reusable_ref(eff_ref), code_mower_agent_rules._validate_bool_or_expr(eff_app, field="use_github_app_token"), code_mower_agent_rules._validate_bool_or_expr(eff_am, field="enable_auto_merge")
            from .config import gate_publisher_from_config as _gate_pub
            if ((detected_gate.get("gate_publisher") if detected_gate is not None else None) or _gate_pub(config)) == "cloud_app" and (m := re.fullmatch(r"v(\d+)\.(\d+)(?:\.(\d+))?", pinned_ref)) and (int(m.group(1)), int(m.group(2))) < (1, 14):
                raise ValueError(f"gate.publisher=cloud_app requires reusable_gate_ref >= v1.14.0 (got {pinned_ref!r})")
            if cloud_audit_ubuntu and (m := re.fullmatch(r"v(\d+)\.(\d+)(?:\.(\d+))?", pinned_ref)) and (int(m.group(1)), int(m.group(2))) < (1, 15):
                raise ValueError(f"--cloud-audit-ubuntu requires reusable_gate_ref >= v1.15.0 or pinned commit SHA (got {pinned_ref!r})")
            if thin_p2_enabled and _needs_conditional_ci_runtime(thin_cur_ci_paths, thin_req_ci_wfs, thin_cond_wfs, thin_cond_ok) and not _ref_supports_conditional_ci(pinned_ref):
                raise ValueError(f"conditional P2-cap CI workflows require reusable_gate_ref >= v2.3.0 (got {pinned_ref!r}); pass --reusable-gate-ref v2.3.0+ or disable audit.p2_round_limit")
            wf_runs = (tuple(w for w in wf_runs if w != "Code Mower Cloud Audits (Ubuntu)") or ("Code Mower Local CLI Audits",)) if cloud_audit_ubuntu else wf_runs
            v_wf_runs, v_auths = code_mower_agent_rules._validate_workflow_run_workflows(wf_runs), code_mower_agent_rules._validate_decision_authorities(decision_authority_list)
            ref_caller = code_mower_agent_rules.render_thin_gate_caller_workflow(reusable_ref=pinned_ref, use_github_app_token=v_app, enable_auto_merge=v_am, policy_profile=policy_profile_name, lane_profile=profile.profile_id, author_env_vars=gate_author_vars, decision_authorities=decision_authority_list, secrets_map=preserved_secrets, fill_default_app_secrets=fill_default_app, author_inputs=preserved_authors, workflow_run_workflows=v_wf_runs, include_checks_token=thin_p2_enabled, gate_publisher=detected_gate.get("gate_publisher") if detected_gate is not None else None)
            rules_text = code_mower_agent_rules.render_agent_rules_markdown(builders=builders, policy_profile=policy_profile_name) if include_agent_rules else ""
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        am_yaml = ("true" if v_am else "false") if type(v_am) is bool else v_am
        author_lines, sep, sec_tail = ref_caller.split(f"      enable_auto_merge: {am_yaml}\n", 1)[1].partition("    secrets:\n")
        secrets_block = f"{sep}{sec_tail}" if sep else ""
        optional_secrets = sorted(set(re.findall(r"\$\{\{\s*secrets\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}", secrets_block)))
        workflow_targets.add(THIN_WORKFLOW_PATH)
        generated_paths.add(THIN_WORKFLOW_PATH)
        workflows.append({"lane": "code-mower-gate", "driver": "gate", "target": THIN_WORKFLOW_PATH})
        generated_files.append({"path": THIN_WORKFLOW_PATH, "source": "thin-workflow-template", "copy_from": THIN_WORKFLOW_TEMPLATE, "package_copy_from": THIN_WORKFLOW_TEMPLATE, "package_copy_first": True, "reusable_ref": pinned_ref, "lane_profile": profile.profile_id, "policy_profile": policy_profile_name, "use_github_app_token": v_app, "use_github_app_token_yaml": ("true" if v_app else "false") if type(v_app) is bool else v_app, "enable_auto_merge": v_am, "enable_auto_merge_yaml": am_yaml, "rendered_author_lines": author_lines, "rendered_secrets_block": secrets_block, "decision_authorities": v_auths, "workflow_run_workflows_yaml": ", ".join(json.dumps(n) for n in v_wf_runs), "discovered_pr_ci_workflows": list(thin_ci_wfs)})
        if include_agent_rules and AGENT_RULES_PATH not in generated_paths:
            generated_paths.add(AGENT_RULES_PATH)
            generated_files.append({"path": AGENT_RULES_PATH, "source": "agent-rules-canonical", "pointer_snippet": code_mower_agent_rules.render_agent_pointer_snippet(), "rendered_text": rules_text})
            if code_mower_agent_rules.agent_rules_ignored_by_gitignore(repo_root):
                warnings.append(f"{AGENT_RULES_PATH}: currently ignored by .gitignore; unignore it so rules can be committed")
        if cloud_audit_ubuntu:
            _append_cloud_audit_ubuntu(config, selected_lanes, workflows, workflow_targets, generated_files, generated_paths, required_secrets, required_variables, True, package_spec=cloud_package_spec, profile_id=profile.profile_id)
        audit_settings, has_root = code_mower_audit_limits.audit_limits_from_config(config), root_adoption_config_present(repo_root)
        display_cfg = PACKAGED_STARTER_CONFIG_NAME if resolved_source_kind == "packaged_starter" else config_path
        data = {"mode": "dry-run", "profile": {"id": profile.profile_id, "description": profile.description, "lanes": list(profile.lanes)}, "config_source": {"kind": resolved_source_kind, "requested_path": display_cfg, "root_config_present": has_root}, "setup_drift_hint": setup_drift_next_step(profile_id=profile.profile_id) if resolved_source_kind == "packaged_starter" and has_root else "", "participant_selection": selection_changes, "transport_selection": {"product": transport_selection[0], "transport": transport_selection[1]} if transport_selection is not None else None, "labels": sorted(set(labels)), "workflows": workflows, "generated_files": generated_files, "required_secrets": sorted(required_secrets), "optional_secrets": sorted(optional_secrets), "required_variables": sorted(required_variables), "human_automation_token": {"required": False, "secret": owner_surface["dispatch_token_env"], "expires_var": owner_surface["dispatch_token_expires_var"], "scopes": list(HUMAN_AUTOMATION_TOKEN_SCOPES)}, "builder_loop": {"enabled": False, "builders": list(builders), "role_eligibility": builder_eligibility, "lanes": [], "ready_label": owner_surface["ready_label"], "owner_labels": [], "wip_cap": owner_surface["builder_wip_cap"], "runner_labels": list(_lane_runner_label_items(owner_surface["lane_runner_labels"])), "runner_enabled_var": owner_surface["lane_runner_enabled_var"]}, "adoption_config": {"path": ADOPTION_CONFIG_PATH, "fields_to_edit": list(ADOPTION_CONFIG_FIELDS), "trusted_author_variables": sorted(dict.fromkeys(gate_author_vars)), "pilot_doctor_command": "code-mower doctor --adoption --profile thin --repo OWNER/REPO --json"}, "repositories": _repository_entries(config), "additional_repositories": list(add_repositories), "audit": {"budget_usd": audit_settings.budget_usd, "budget_description": audit_settings.budget_description, "max_diff_bytes": audit_settings.max_diff_bytes, "max_diff_hard_limit_bytes": audit_settings.max_diff_hard_limit_bytes}, "merge_authority_lanes": merge_authority_lanes, "informational_lanes": informational_lanes, "merge_authority_excludes_author": json.loads(author_exclusion_json)["enabled"], "tracker": "jira_cloud" if isinstance(config.get("tracker"), Mapping) and config["tracker"].get("kind") == "jira_cloud" else "github", "smoke_tests": smoke_tests, "warnings": warnings}
        lines = ["Code Mower init dry-run", f"Profile: {profile.profile_id}", f"Reusable gate ref: {pinned_ref}", "Generated files:", *(f"- {e['path']} ({e['source']})" for e in generated_files), "Optional secrets:", *(f"- {s}" for s in sorted(optional_secrets)), *(("", "Warnings:", *(f"- {w}" for w in warnings)) if warnings else ())]
        if graphify:
            g = {"mode": "guidance_only", "package_spec": "graphifyy==0.9.58", "wheel_sha256": "e239803288e91c723d6e30540860bd6d5a1dc3f0914b9fc1104b0233e98aaeb8", "guidance": "https://github.com/codemower-ai/code-mower/blob/v1.4.1/docs/graphify-setup.md", "instructions": "Acquire the exact wheel in a separate environment and verify its SHA-256 before installation. Review docs/graphify-setup.md and the containment requirements before any explicit code-only/no-cluster build. This selector installs, invokes and indexes nothing; it does not enable context."}
            data["optional_integrations"] = {"graphify": g}
            lines.extend(["", "Optional Graphify setup (guidance only):", f"- separate-environment pin: {g['package_spec']}", f"- wheel SHA-256: {g['wheel_sha256']}", f"- {g['instructions']}", f"- setup guide: {g['guidance']}"])
        return RenderedPlan(text="\n".join(lines) + "\n", data=data)

    for target, source, mode in (
        (".github/workflows/builder-lineage-producer.yml", "workflows/builder-lineage-producer.yml.j2", None),
        ("tools/lanes/lineage-producer.sh", "lanes/lineage-producer.sh", "0755"),
    ):
        if target not in generated_paths:
            generated_paths.add(target)
            entry = {"path": target, "source": "lineage-producer",
                "copy_from": "templates/" + source, "package_copy_from": "templates/" + source}
            if mode is not None:
                entry["mode"] = mode
            generated_files.append(entry)

    for lane_id, lane in selected_lanes.items():
        lane_labels = _labels_for(lane)
        labels.extend(str(lane_labels[key]) for key in ("needs", "done", "blocked"))
        if lane.get("merge_authority"):
            merge_authority_lanes.append(lane_id)
        if lane.get("informational"):
            informational_lanes.append(lane_id)
        required_secrets.update(required_secret_entries_for_lane(lane))
        for target in _workflow_targets(lane_id, lane):
            if target in workflow_targets:
                warnings.append(f"{lane_id}: workflow target {target} collides with another lane")
                continue
            workflow_targets.add(target)
            workflows.append(
                {
                    "lane": lane_id,
                    "driver": str(lane["driver"]),
                    "target": target,
                }
            )
            if target not in generated_paths:
                generated_paths.add(target)
                generated_files.append(
                    _workflow_entry_for_target(
                        lane_id,
                        lane,
                        target,
                        author_exclusion_json=author_exclusion_json,
                        decision_authorities=decision_authorities,
                    )
                )
        if lane.get("driver") in {"local_cli", "hosted_bridge", "api_model"}:
            trailer_lane = _trailer_lane_name(lane_id, lane)
            trailer_module = _lane_module_name(trailer_lane)
            path = f"tools/lane_configs/{trailer_module}.py"
            if path in generated_paths:
                warnings.append(f"{lane_id}: generated file {path} collides with another lane")
            else:
                generated_paths.add(path)
                entry = {"path": path, "source": "lane-config-template"}
                # Claude and Codex used to be emitted twice: once here as a
                # placeholder and once through PRODUCT_SUPPORT_FILES as the
                # real package helper. Keep the fix deliberately scoped to
                # those two duplicate entries; other lane templates retain
                # their established placeholder behavior.
                if trailer_module in {"claude", "codex"} or (
                    trailer_module == "antigravity_cli" and _lane_uses_attested_publication(trailer_lane, lane)
                ):
                    entry.update(
                        {
                            "copy_from": f"src/code_mower/lane_configs/{trailer_module}.py",
                            "package_copy_from": f"lane_configs/{trailer_module}.py",
                            "package_copy_first": True,
                        }
                    )
                generated_files.append(entry)
        smoke_tests.extend(_lane_smoke_tests(lane_id, lane, package_mode=package_mode))
        warnings.extend(_lane_warnings(lane_id, lane, package_mode=package_mode))

    for label in (
        owner_surface["needs_owner_label"],
        owner_surface["owner_decision_label"],
        owner_surface["owner_sitting_label"],
        owner_surface["gate_override_label"],
        owner_surface["auto_merge_label"],
    ):
        if label:
            labels.append(label)
    for label in _builder_labels_by_lane(author_exclusion).values():
        labels.append(label)
    for rule in [*agent_pr_rules, *fix_round_rules]:
        label = str(rule.get("builder_label") or "")
        if label:
            labels.append(label)
    if builder_entries:
        labels.append(owner_surface["ready_label"])
        for entry in builder_entries:
            labels.append(str(entry["builder_label"]))
            labels.append(str(entry["dispatch_label"]))

    audit_settings = code_mower_audit_limits.audit_limits_from_config(config)
    local_audit_entries = _local_audit_entries(selected_lanes, audit_settings)
    human_token_required = human_automation_token_required(
        config,
        tuple(selected_lanes.items()),
    )
    if human_token_required:
        required_secrets.add(owner_surface["dispatch_token_env"])
        required_variables.add(owner_surface["dispatch_token_expires_var"])
    if builder_entries:
        required_secrets.add(owner_surface["dispatch_token_env"])
        required_variables.add(owner_surface["dispatch_token_expires_var"])
        if any(str(entry.get("mac_runner") or "") == "true" for entry in builder_entries):
            required_variables.add(owner_surface["lane_runner_enabled_var"])
    if any(entry["lane"] in ATTESTED_LOCAL_AUDIT_LANES for entry in local_audit_entries):
        workflow_targets.add(AUDIT_PUBLICATION_WORKFLOW_PATH)
        workflows.append({"lane": "local-audit-publication", "driver": "local_cli",
                          "target": AUDIT_PUBLICATION_WORKFLOW_PATH})
        generated_paths.add(AUDIT_PUBLICATION_WORKFLOW_PATH)
        generated_files.append({"path": AUDIT_PUBLICATION_WORKFLOW_PATH,
            "source": "local-audit-publication-workflow-template",
            "copy_from": "templates/workflows/local-audit-publication.yml.j2",
            "package_copy_from": "templates/workflows/local-audit-publication.yml.j2"})
    if local_audit_entries and LOCAL_AUDIT_WORKFLOW_PATH not in generated_paths:
        required_variables.add(owner_surface["local_audit_runner_enabled_var"])
        workflow_targets.add(LOCAL_AUDIT_WORKFLOW_PATH)
        workflows.append(
            {
                "lane": "local-cli-audits",
                "driver": "local_cli",
                "target": LOCAL_AUDIT_WORKFLOW_PATH,
            }
        )
        generated_paths.add(LOCAL_AUDIT_WORKFLOW_PATH)
        generated_files.append(
            _local_audit_workflow_entry(
                local_audit_entries,
                local_audit_runner_label=owner_surface["local_audit_runner_label"],
                local_audit_runner_labels=owner_surface["local_audit_runner_labels"],
                local_audit_runner_enabled_var=owner_surface[
                    "local_audit_runner_enabled_var"
                ],
                gate_enabled=bool(merge_authority_lanes),
            )
        )
        request_entry = dict(generated_files[-1])
        publication_entries = tuple(e for e in local_audit_entries if e["lane"] in ATTESTED_LOCAL_AUDIT_LANES)
        lane_labels_map = {
            str(e["needs_label"]): str(e["lane"])
            for e in publication_entries
            if e.get("needs_label") and e.get("lane")
        }
        request_entry.update(local_audit_label_match=_local_audit_label_expression(publication_entries, "event") or "false",
                             local_audit_label_contains=_local_audit_label_expression(publication_entries, "pull_request") or "false",
                             local_audit_lane_labels_json=json.dumps(lane_labels_map, separators=(",", ":"), sort_keys=True))
        request_path = ".github/workflows/local-audit-request.yml"
        request_entry.update(path=request_path,
                             copy_from="templates/workflows/local-audit-request.yml.j2",
                             package_copy_from="templates/workflows/local-audit-request.yml.j2")
        generated_files.append(request_entry)
        generated_paths.add(request_path)
        workflow_targets.add(request_path)
        workflows.append({"lane": "local-audit-request", "driver": "local_cli", "target": request_path})

    if cloud_audit_ubuntu:
        _append_cloud_audit_ubuntu(config, selected_lanes, workflows, workflow_targets, generated_files, generated_paths, required_secrets, required_variables, False, package_spec=cloud_package_spec, profile_id=profile.profile_id)

    if builder_entries and BUILDER_DISPATCH_WORKFLOW_PATH not in generated_paths:
        workflow_targets.add(BUILDER_DISPATCH_WORKFLOW_PATH)
        workflows.append(
            {
                "lane": "builder-dispatch",
                "driver": "builder_dispatch",
                "target": BUILDER_DISPATCH_WORKFLOW_PATH,
            }
        )
        generated_paths.add(BUILDER_DISPATCH_WORKFLOW_PATH)
        generated_files.append(
            _dispatch_lanes_workflow_entry(
                builder_entries,
                owner_surface,
                decision_authorities=decision_authority_list,
            )
        )

    mac_runner_entries = tuple(
        entry
        for entry in builder_entries
        if str(entry.get("mac_runner") or "") == "true"
    )
    if mac_runner_entries and LANE_MAC_RUNNER_WORKFLOW_PATH not in generated_paths:
        workflow_targets.add(LANE_MAC_RUNNER_WORKFLOW_PATH)
        workflows.append(
            {
                "lane": "lane-mac-runner",
                "driver": "lane_mac_runner",
                "target": LANE_MAC_RUNNER_WORKFLOW_PATH,
            }
        )
        generated_paths.add(LANE_MAC_RUNNER_WORKFLOW_PATH)
        generated_files.append(_lane_mac_runner_workflow_entry(builder_entries, owner_surface))

    if mac_runner_entries and LANE_MAC_RUNNER_SCRIPT_PATH not in generated_paths:
        generated_paths.add(LANE_MAC_RUNNER_SCRIPT_PATH)
        generated_files.append(
            _lane_mac_runner_script_entry(
                builder_entries,
                audit_rearm_entries,
                owner_surface,
                config=config,
                decision_authorities=decision_authority_list,
            )
        )

    if builder_entries and LANE_STANDING_README_PATH not in generated_paths:
        generated_paths.add(LANE_STANDING_README_PATH)
        generated_files.append(_lane_standing_readme_entry(builder_entries, owner_surface))
    for entry in builder_entries:
        target = str(entry["doc_target"])
        if target in generated_paths:
            warnings.append(f"lane standing instruction target {target} collides")
            continue
        generated_paths.add(target)
        generated_files.append(_lane_standing_file_entry(entry, owner_surface))

    from .policy_profiles import policy_profile_from_config
    try:
        policy_profile_name = policy_profile_from_config(config).name
    except ValueError as exc:
        raise ConfigError(str(exc)) from None

    if (reusable_gate_ref is not None or use_github_app_token not in (None, False)) and not merge_authority_lanes:
        raise ConfigError(
            f"--reusable-gate-ref requires a profile with at least one merge-authority lane; profile {profile.profile_id!r} has none"
        )

    effective_reusable_ref = reusable_gate_ref
    if effective_reusable_ref is None and merge_authority_lanes and detected_gate is not None:
        effective_reusable_ref = str(detected_gate["reusable_gate_ref"])
    if use_github_app_token is not None:
        effective_use_app_token: bool | str = use_github_app_token
    elif detected_gate is not None:
        effective_use_app_token = detected_gate["use_github_app_token"]
    elif effective_reusable_ref is not None:
        try:
            effective_use_app_token = code_mower_agent_rules.existing_gate_uses_github_app_token(repo_root)
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
    else:
        effective_use_app_token = False
    if detected_gate is not None:
        effective_enable_auto_merge: bool | str = detected_gate["enable_auto_merge"]
    elif effective_reusable_ref is not None:
        try:
            effective_enable_auto_merge = code_mower_agent_rules.existing_gate_enables_auto_merge(repo_root)
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
    else:
        effective_enable_auto_merge = True

    if merge_authority_lanes and GATE_WORKFLOW_PATH not in generated_paths:
        if repo_root is not None:
            if _is_code_mower_gate_file(Path(repo_root) / ".github/workflows/code-mower-gate.yaml"):
                raise ConfigError(f"existing .github/workflows/code-mower-gate.yaml conflicts with {GATE_WORKFLOW_PATH}; remove or rename it so only one workflow publishes code-mower/gate")
            for thin_rel in code_mower_agent_rules.THIN_WORKFLOW_RELPATHS:
                if _is_code_mower_gate_file(Path(repo_root) / thin_rel):
                    raise ConfigError(f"existing {thin_rel} conflicts with {GATE_WORKFLOW_PATH}; remove {thin_rel} first so only one workflow publishes code-mower/gate")
        workflow_targets.add(GATE_WORKFLOW_PATH)
        workflows.append(
            {
                "lane": "code-mower-gate",
                "driver": "gate",
                "target": GATE_WORKFLOW_PATH,
            }
        )
        generated_paths.add(GATE_WORKFLOW_PATH)
        from .config import gate_publisher_from_config as _gate_pub
        if ((detected_gate.get("gate_publisher") if detected_gate is not None else None) or _gate_pub(config)) == "cloud_app" and (effective_reusable_ref is None or ((m := re.fullmatch(r"v(\d+)\.(\d+)(?:\.(\d+))?", effective_reusable_ref)) and (int(m.group(1)), int(m.group(2))) < (1, 14))):
            raise ConfigError(f"gate.publisher=cloud_app requires reusable_gate_ref >= v1.14.0 (got {effective_reusable_ref!r}); use --profile thin or --reusable-gate-ref v1.14.0+")
        if cloud_audit_ubuntu and effective_reusable_ref is not None and (m := re.fullmatch(r"v(\d+)\.(\d+)(?:\.(\d+))?", effective_reusable_ref)) and (int(m.group(1)), int(m.group(2))) < (1, 15):
            raise ConfigError(f"--cloud-audit-ubuntu requires reusable_gate_ref >= v1.15.0 or pinned commit SHA (got {effective_reusable_ref!r})")
        if effective_reusable_ref is not None:
            if detected_gate is not None and detected_gate.get("invalid_secrets"):
                raise ConfigError(
                    "existing thin gate workflow has unsupported secrets configuration; reconcile manually"
                )
            if detected_gate is not None and detected_gate.get("invalid_author_inputs"):
                raise ConfigError(
                    "existing thin gate workflow has unsupported audit author inputs; reconcile manually"
                )
            if detected_gate is not None and detected_gate.get("invalid_workflow_run_workflows"):
                raise ConfigError(
                    "existing thin gate workflow has unsupported on: trigger configuration; reconcile manually"
                )
            if detected_gate is not None and detected_gate.get("invalid_job_if"):
                raise ConfigError(
                    "existing thin gate workflow has a custom job if: condition; reconcile manually"
                )
            if detected_gate is not None and detected_gate.get("invalid_permissions"):
                raise ConfigError(
                    "existing thin gate workflow has custom permissions; reconcile manually"
                )
            if detected_gate is not None and detected_gate.get("invalid_policy_profile"):
                raise ConfigError(
                    "existing thin gate workflow has an invalid policy_profile input; reconcile manually"
                )
            detected_policy_profile = (
                detected_gate.get("policy_profile") if detected_gate is not None else None
            )
            if (
                isinstance(detected_policy_profile, str)
                and detected_policy_profile != policy_profile_name
            ):
                raise ConfigError(
                    f"existing thin gate workflow specifies policy_profile {detected_policy_profile!r}, "
                    f"which differs from code-mower.yml ({policy_profile_name!r}); "
                    "update audit.policy_profile in code-mower.yml or reconcile the gate workflow manually"
                )
            gate_author_vars = tuple(dict.fromkeys(
                _authors_env_for_lane(lid, lane) for lid, lane in selected_lanes.items()
                if lane.get("merge_authority") and _authors_env_for_lane(lid, lane)
            ))
            from .context_contract import normalize_policy as _normalize_context_policy
            from .p2_gate_bridge import p2_cap_json_from_config as _p2_cap_json_from_config
            reusable_p2_enabled = _p2_cap_enabled_for_config(config)
            default_branches = _default_branches_from_config(config)
            has_push_ci = _has_push_ci_workflows(repo_root)
            cur_ci_wfs = _discover_pr_ci_workflows(repo_root)
            cur_ci_paths = _discover_pr_ci_workflows(repo_root, return_paths=True)
            cur_req_ci_wfs = _discover_pr_ci_workflows(repo_root, unconditional_only=True, return_paths=True, default_branches=default_branches)
            cur_cond_ci_wfs, cur_cond_complete = _discover_conditional_pr_ci_workflows(repo_root, default_branches=default_branches)
            reusable_ci_wfs = cur_ci_wfs if reusable_p2_enabled else ()
            reusable_ci_paths = cur_ci_paths if reusable_p2_enabled else ()
            reusable_req_ci_wfs = cur_req_ci_wfs if reusable_p2_enabled else ()
            reusable_cond_ci_wfs = cur_cond_ci_wfs if reusable_p2_enabled else ()
            legacy_ci_wfs = _discover_pr_ci_workflows(repo_root, legacy_v1110=True)
            legacy_ci_paths = _discover_pr_ci_workflows(repo_root, return_paths=True, legacy_v1110=True)
            legacy_req_ci_wfs = _discover_pr_ci_workflows(repo_root, unconditional_only=True, return_paths=True, legacy_v1110=True)
            legacy_ref_ci_wfs = _discover_pr_ci_workflows(repo_root, legacy_ref_strip=True)
            legacy_ref_ci_paths = _discover_pr_ci_workflows(repo_root, return_paths=True, legacy_ref_strip=True)
            legacy_ref_req_ci_wfs = _discover_pr_ci_workflows(repo_root, unconditional_only=True, return_paths=True, legacy_ref_strip=True)
            ci_inspected = repo_root is not None
            rt_ok = _standalone_runtime_supports_conditional_ci(repo_root)
            uses_branch_ci = _uses_pr_ci_branch_filter(repo_root, reusable_req_ci_wfs) if reusable_p2_enabled else False
            current_ci_wfs = _required_p2_ci_workflows(reusable_ci_paths, reusable_req_ci_wfs, repo_inspected=ci_inspected, has_push_ci=has_push_ci, conditional_ci_complete=cur_cond_complete) if reusable_p2_enabled else ()
            cur_rt_fc = reusable_p2_enabled and bool(reusable_cond_ci_wfs) and (bool(current_ci_wfs) or len(reusable_ci_paths) > 1) and not rt_ok
            current_p2_json = _p2_cap_json_from_config(
                config,
                owner_decision_label=owner_surface["owner_decision_label"],
                ci_workflows=current_ci_wfs,
                ci_default_branches=default_branches if (uses_branch_ci and current_ci_wfs) else None,
                conditional_ci_workflows=reusable_cond_ci_wfs or None,
                ci_discovery_incomplete=(not cur_cond_complete) if reusable_p2_enabled else False,
                fail_closed_limit=cur_rt_fc,
            )
            accepted_p2_jsons: list[str] = [current_p2_json]
            if reusable_p2_enabled:
                from .config import effective_blocker_severities_from_config as _eff_blockers
                if bool(reusable_cond_ci_wfs) or not cur_cond_complete:
                    for fc in (False, True):
                        accepted_p2_jsons.append(_p2_cap_json_from_config(config, owner_decision_label=owner_surface["owner_decision_label"], ci_workflows=current_ci_wfs, ci_default_branches=default_branches if (uses_branch_ci and current_ci_wfs) else None, conditional_ci_workflows=reusable_cond_ci_wfs or None, fail_closed_limit=fc))
                for all_paths, req_wfs in ((legacy_ci_paths, legacy_req_ci_wfs), (legacy_ref_ci_paths, legacy_ref_req_ci_wfs)):
                    accepted_p2_jsons.append(
                        _p2_cap_json_from_config(
                            config,
                            owner_decision_label=owner_surface["owner_decision_label"],
                            ci_workflows=_required_p2_ci_workflows(all_paths, req_wfs, repo_inspected=ci_inspected),
                        )
                    )
                if "P2" not in _eff_blockers(config, include_path_escalations=False):
                    legacy_disabled_cfg = {**config, "audit": {**(config.get("audit") or {}), "p2_round_limit": None}}
                    accepted_p2_jsons.append(
                        _p2_cap_json_from_config(
                            legacy_disabled_cfg, owner_decision_label=owner_surface["owner_decision_label"]
                        )
                    )
            else:
                raw_audit = dict(config.get("audit") or {})
                raw_audit.pop("blocker_severities", None)
                raw_audit.pop("policy_profile", None)
                if "p2_round_limit" in raw_audit and raw_audit["p2_round_limit"] is None:
                    raw_audit.pop("p2_round_limit", None)
                unfiltered_cfg = {**config, "audit": raw_audit}
                cur_uses_branch_ci = _uses_pr_ci_branch_filter(repo_root, cur_req_ci_wfs)
                for all_paths, req_wfs, cond_wfs, cond_ok, push_ci, use_br in (
                    (cur_ci_paths, cur_req_ci_wfs, cur_cond_ci_wfs, cur_cond_complete, has_push_ci, cur_uses_branch_ci),
                    (legacy_ci_paths, legacy_req_ci_wfs, (), True, False, False),
                    (legacy_ref_ci_paths, legacy_ref_req_ci_wfs, (), True, False, False),
                ):
                    cand_ci_wfs = _required_p2_ci_workflows(all_paths, req_wfs, repo_inspected=ci_inspected, has_push_ci=push_ci, conditional_ci_complete=cond_ok)
                    cand_rt_fc = bool(cond_wfs) and (bool(cand_ci_wfs) or len(all_paths) > 1) and not rt_ok
                    for inc_flag, fc_flag in ((not cond_ok, cand_rt_fc), *(((False, False), (False, True)) if (cond_wfs or not cond_ok) else ())):
                        accepted_p2_jsons.append(_p2_cap_json_from_config(unfiltered_cfg, owner_decision_label=owner_surface["owner_decision_label"], ci_workflows=cand_ci_wfs, ci_default_branches=default_branches if (use_br and cand_ci_wfs) else None, conditional_ci_workflows=cond_wfs or None, ci_discovery_incomplete=inc_flag, fail_closed_limit=fc_flag))
            # Accept legacy standalone gate payloads whose optional CI metadata or empty ci_workflows differed across releases.
            for strip_key in ("conditional_ci_workflows", "ci_discovery_incomplete", "ci_default_branches"):
                for candidate_json in list(accepted_p2_jsons):
                    cand_data = json.loads(candidate_json)
                    if isinstance(cand_data, Mapping) and strip_key in cand_data:
                        accepted_p2_jsons.append(json.dumps({k: v for k, v in cand_data.items() if k != strip_key}, separators=(",", ":"), sort_keys=True))
            for candidate_json in list(accepted_p2_jsons):
                cand_data = json.loads(candidate_json)
                if isinstance(cand_data, Mapping) and cand_data.get("p2_round_limit") is not None:
                    if cand_data.get("ci_workflows") == []:
                        accepted_p2_jsons.append(
                            json.dumps({k: v for k, v in cand_data.items() if k != "ci_workflows"}, separators=(",", ":"), sort_keys=True)
                        )
                    elif "ci_workflows" not in cand_data:
                        accepted_p2_jsons.append(
                            json.dumps({**cand_data, "ci_workflows": []}, separators=(",", ":"), sort_keys=True)
                        )
            _ctx_pol = _normalize_context_policy(config.get("context"))
            gate_lane_entries = [_gate_lane_entry(lid, lane) for lid, lane in selected_lanes.items() if lane.get("merge_authority")]
            accepted_gate_lanes_jsons = tuple(
                dict.fromkeys(
                    json.dumps(payload, sort_keys=True, separators=(",", ":"))
                    for payload in (
                        gate_lane_entries,
                        _legacy_gate_lanes_payload(gate_lane_entries, strip_antigravity_v220=False),
                        _legacy_gate_lanes_payload(gate_lane_entries, strip_antigravity_v220=True),
                    )
                )
            )
            expected_standalone_env: dict[str, str | tuple[str, ...]] = {
                "CODE_MOWER_CONTEXT_REQUIRED": "true" if (_ctx_pol and _ctx_pol.get("required")) else "false",
                "CODE_MOWER_GATE_AUTO_MERGE_LABEL": owner_surface["auto_merge_label"],
                "CODE_MOWER_GATE_OVERRIDE_LABEL": owner_surface["gate_override_label"],
                "CODE_MOWER_OWNER_LABEL": owner_surface["needs_owner_label"],
                "CODE_MOWER_OWNER_SITTING_LABEL": owner_surface["owner_sitting_label"],
                "CODE_MOWER_OWNER_LOGIN": (
                    ""
                    if owner_surface["owner_login"].strip().lower() == "todo_owner_login"
                    else owner_surface["owner_login"].strip()
                ),
                "CODE_MOWER_DECISION_AUTHORITIES": decision_authorities,
                "CODE_MOWER_AUTHOR_EXCLUSION_JSON": author_exclusion_json,
                "CODE_MOWER_GATE_LANES_JSON": accepted_gate_lanes_jsons,
                "CODE_MOWER_P2_CAP_JSON": tuple(dict.fromkeys(accepted_p2_jsons)),
            }
            try:
                preserved_secrets = (
                    detected_gate.get("secrets")
                    if detected_gate is not None
                    else code_mower_agent_rules.existing_gate_secret_mappings(
                        repo_root,
                        expected_env=expected_standalone_env,
                    )
                )
                preserved_authors = (
                    detected_gate.get("author_inputs")
                    if detected_gate is not None
                    else code_mower_agent_rules.existing_gate_author_inputs(
                        repo_root, author_env_vars=gate_author_vars
                    )
                )
                preserved_wf_runs = (
                    detected_gate.get("workflow_run_workflows")
                    if detected_gate is not None
                    else code_mower_agent_rules.existing_gate_workflow_run_workflows(repo_root)
                )
            except ValueError as exc:
                raise ConfigError(str(exc)) from None
            explicit_enable_app = use_github_app_token not in (None, False)
            merged_wf_runs = _reconcile_thin_workflow_run_workflows(
                preserved_wf_runs,
                cur_ci_wfs=cur_ci_wfs,
                legacy_ci_wfs=legacy_ci_wfs,
                legacy_ref_ci_wfs=legacy_ref_ci_wfs,
                target_ci_wfs=reusable_ci_wfs,
            )
            if reusable_p2_enabled and _needs_conditional_ci_runtime(cur_ci_paths, cur_req_ci_wfs, cur_cond_ci_wfs, cur_cond_complete) and not _ref_supports_conditional_ci(effective_reusable_ref):
                raise ConfigError(f"conditional P2-cap CI workflows require reusable_gate_ref >= v2.3.0 (got {effective_reusable_ref!r}); pass --reusable-gate-ref v2.3.0+ or disable audit.p2_round_limit")
            try:
                thin_text = code_mower_agent_rules.render_thin_gate_caller_workflow(
                    reusable_ref=effective_reusable_ref, use_github_app_token=effective_use_app_token,
                    enable_auto_merge=effective_enable_auto_merge,
                    policy_profile=policy_profile_name, lane_profile=profile.profile_id,
                    author_env_vars=gate_author_vars, decision_authorities=decision_authority_list,
                    secrets_map=preserved_secrets, fill_default_app_secrets=explicit_enable_app,
                    author_inputs=preserved_authors,
                    workflow_run_workflows=merged_wf_runs,
                    include_checks_token=reusable_p2_enabled,
                    gate_publisher=detected_gate.get("gate_publisher") if detected_gate is not None else None,
                )
            except ValueError as exc:
                raise ConfigError(str(exc)) from None
            if effective_use_app_token is not False:
                required_secrets.update(
                    code_mower_agent_rules.app_secret_names_from_mappings(
                        preserved_secrets, fill_defaults=explicit_enable_app
                    )
                )
            gate_entry: dict[str, Any] = {
                "path": GATE_WORKFLOW_PATH, "source": "thin-reusable-gate-caller",
                "reusable_ref": effective_reusable_ref, "use_github_app_token": effective_use_app_token,
                "enable_auto_merge": effective_enable_auto_merge, "rendered_text": thin_text,
                "discovered_pr_ci_workflows": list(reusable_ci_wfs),
            }
        else:
            p2_enabled = _p2_cap_enabled_for_config(config)
            default_branches = _default_branches_from_config(config)
            has_push_ci = _has_push_ci_workflows(repo_root)
            cur_ci_wfs = _discover_pr_ci_workflows(repo_root)
            cur_ci_paths = _discover_pr_ci_workflows(repo_root, return_paths=True)
            cur_req_ci_wfs = _discover_pr_ci_workflows(repo_root, unconditional_only=True, return_paths=True, default_branches=default_branches)
            cur_cond_ci_wfs, cur_cond_complete = _discover_conditional_pr_ci_workflows(repo_root, default_branches=default_branches)
            v1110_ci_wfs = _discover_pr_ci_workflows(repo_root, legacy_v1110=True)
            v1110_ci_paths = _discover_pr_ci_workflows(repo_root, return_paths=True, legacy_v1110=True)
            v1110_req_ci_wfs = _discover_pr_ci_workflows(repo_root, unconditional_only=True, return_paths=True, legacy_v1110=True)
            legacy_ref_ci_wfs = _discover_pr_ci_workflows(repo_root, legacy_ref_strip=True)
            legacy_ref_ci_paths = _discover_pr_ci_workflows(repo_root, return_paths=True, legacy_ref_strip=True)
            legacy_ref_req_ci_wfs = _discover_pr_ci_workflows(repo_root, unconditional_only=True, return_paths=True, legacy_ref_strip=True)
            uses_branch_ci = _uses_pr_ci_branch_filter(repo_root, cur_req_ci_wfs)
            gate_entry = _gate_workflow_entry(
                config,
                selected_lanes,
                author_exclusion_json=author_exclusion_json,
                owner_label=owner_surface["needs_owner_label"],
                owner_decision_label=owner_surface["owner_decision_label"],
                owner_sitting_label=owner_surface["owner_sitting_label"],
                owner_login=owner_surface["owner_login"],
                gate_override_label=owner_surface["gate_override_label"],
                auto_merge_label=owner_surface["auto_merge_label"],
                decision_authorities=decision_authorities,
                workflow_run_workflows=cur_ci_wfs if p2_enabled else (),
                required_ci_workflows=cur_req_ci_wfs if p2_enabled else (),
                current_enabled_workflow_run_workflows=cur_ci_wfs if not p2_enabled else None,
                current_enabled_required_ci_workflows=cur_req_ci_wfs if not p2_enabled else None,
                v1110_workflow_run_workflows=v1110_ci_wfs,
                v1110_required_ci_workflows=v1110_req_ci_wfs,
                legacy_ref_workflow_run_workflows=legacy_ref_ci_wfs,
                legacy_ref_required_ci_workflows=legacy_ref_req_ci_wfs,
                all_pr_ci_paths=cur_ci_paths,
                v1110_all_pr_ci_paths=v1110_ci_paths,
                legacy_ref_all_pr_ci_paths=legacy_ref_ci_paths,
                ci_discovery_inspected=repo_root is not None,
                has_push_ci=has_push_ci,
                ci_default_branches=default_branches if uses_branch_ci else None,
                conditional_ci_workflows=cur_cond_ci_wfs if p2_enabled else (),
                current_enabled_conditional_ci_workflows=cur_cond_ci_wfs if not p2_enabled else None,
                conditional_ci_complete=cur_cond_complete,
                standalone_runtime_supports_conditional_ci=_standalone_runtime_supports_conditional_ci(repo_root),
            )
        generated_files.append(gate_entry)

    if include_agent_rules and AGENT_RULES_PATH not in generated_paths:
        try:
            rules_text = code_mower_agent_rules.render_agent_rules_markdown(builders=builders, policy_profile=policy_profile_name)
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        generated_paths.add(AGENT_RULES_PATH)
        generated_files.append({
            "path": AGENT_RULES_PATH, "source": "agent-rules-canonical",
            "pointer_snippet": code_mower_agent_rules.render_agent_pointer_snippet(), "rendered_text": rules_text,
        })
        if code_mower_agent_rules.agent_rules_ignored_by_gitignore(repo_root):
            warnings.append(
                f"{AGENT_RULES_PATH}: currently ignored by .gitignore; replace '.code-mower/' with "
                "'**/.code-mower/', '!/.code-mower/', '/.code-mower/*', and '!/.code-mower/AGENT_RULES.md' "
                "so generated agent rules can be committed while nested runtime state stays ignored"
            )

    has_audit_lanes = any(lane.get("type") == "audit" for lane in selected_lanes.values())
    if has_audit_lanes and GATE_HEALTH_WORKFLOW_PATH not in generated_paths:
        if local_audit_entries:
            required_secrets.add("CODE_MOWER_GATE_HEALTH_RUNNER_TOKEN")
        workflow_targets.add(GATE_HEALTH_WORKFLOW_PATH)
        workflows.append(
            {
                "lane": "code-mower-gate-health",
                "driver": "gate_health",
                "target": GATE_HEALTH_WORKFLOW_PATH,
            }
        )
        generated_paths.add(GATE_HEALTH_WORKFLOW_PATH)
        generated_files.append(
            _gate_health_workflow_entry(
                selected_lanes,
                owner_surface,
                author_exclusion_json=author_exclusion_json,
                include_local_audit_runner=bool(local_audit_entries),
            )
        )

    if (
        (agent_pr_rules or agent_pr_authors)
        and audit_rearm_entries
        and AGENT_PR_LABELER_WORKFLOW_PATH not in generated_paths
    ):
        required_secrets.add(owner_surface["dispatch_token_env"])
        workflow_targets.add(AGENT_PR_LABELER_WORKFLOW_PATH)
        workflows.append(
            {
                "lane": "code-mower-agent-pr-labeler",
                "driver": "agent_pr_labeler",
                "target": AGENT_PR_LABELER_WORKFLOW_PATH,
            }
        )
        generated_paths.add(AGENT_PR_LABELER_WORKFLOW_PATH)
        clear_stale_lanes = sorted(
            {
                lane_id
                for lane_id, lane in selected_lanes.items()
                if isinstance(lane.get("review_hygiene"), Mapping)
                and bool(lane["review_hygiene"].get("workflow"))
            }
        )
        generated_files.append(
            _agent_pr_labeler_workflow_entry(
                agent_pr_rules,
                audit_rearm_entries,
                owner_surface,
                authors=agent_pr_authors,
                trusted_authors=_audit_trusted_authors_map(selected_lanes),
                exclude_author=bool(author_exclusion.get("enabled", True)),
                clear_stale_lanes=clear_stale_lanes,
            )
        )

    if (
        fix_round_rules
        and audit_rearm_entries
        and FIX_ROUND_DISPATCH_WORKFLOW_PATH not in generated_paths
    ):
        required_secrets.add(owner_surface["dispatch_token_env"])
        workflow_targets.add(FIX_ROUND_DISPATCH_WORKFLOW_PATH)
        workflows.append(
            {
                "lane": "code-mower-fix-round-dispatch",
                "driver": "fix_round_dispatch",
                "target": FIX_ROUND_DISPATCH_WORKFLOW_PATH,
            }
        )
        generated_paths.add(FIX_ROUND_DISPATCH_WORKFLOW_PATH)
        generated_files.append(
            _fix_round_dispatch_workflow_entry(
                fix_round_rules,
                audit_rearm_entries,
                owner_surface,
            )
        )

    cleanup_path = ".github/workflows/audit-label-cleanup.yml"
    if cleanup_path not in generated_paths:
        required_secrets.add("AUDIT_LABEL_CLEANUP_TOKEN")
        generated_paths.add(cleanup_path)
        generated_files.append(
            {
                "path": cleanup_path,
                "source": "shared-cleanup-template",
                "copy_from": "templates/workflows/audit-label-cleanup.yml.j2",
                "package_copy_from": "templates/workflows/audit-label-cleanup.yml.j2",
            }
        )
    for lane_id, lane in selected_lanes.items():
        hygiene = lane.get("review_hygiene")
        if not isinstance(hygiene, Mapping) or not hygiene:
            continue
        stale_path = str(hygiene["workflow"])
        stale_lane = _trailer_lane_name(lane_id, lane)
        if stale_path not in generated_paths:
            generated_paths.add(stale_path)
            generated_files.append(
                {
                    "path": stale_path,
                    "source": "shared-stale-label-template",
                    "copy_from": "templates/workflows/review-clear-stale.yml.j2",
                    "package_copy_from": "templates/workflows/review-clear-stale.yml.j2",
                    "stale_lane": stale_lane,
                    "local_audit_runner_enabled_var": owner_surface[
                        "local_audit_runner_enabled_var"
                    ],
                    "local_review_dispatch": (
                        lane.get("driver") == "local_cli"
                        and _lane_uses_attested_publication(stale_lane, lane)
                    ),
                    "authors_env": _authors_env_for_lane(lane_id, lane),
                    "author_exclusion_json": author_exclusion_json,
                    "decision_authorities": decision_authorities,
                }
            )
    for target, copy_from, source_name in OWNER_SURFACE_WORKFLOW_FILES:
        if target in generated_paths:
            warnings.append(f"owner surface workflow target {target} collides")
            continue
        generated_paths.add(target)
        generated_files.append(
            _owner_surface_workflow_entry(target, copy_from, source_name, owner_surface)
        )
    for target, copy_from, package_copy_from, source_name in STARTER_DATA_FILES:
        if target in generated_paths:
            warnings.append(f"starter data target {target} collides with another generated file")
            continue
        generated_paths.add(target)
        generated_files.append(
            {
                "path": target,
                "source": source_name,
                "copy_from": copy_from,
                "package_copy_from": package_copy_from,
            }
        )
    for target, package_copy_from, source_name, mode in PRODUCT_SUPPORT_FILES:
        if target in generated_paths:
            warnings.append(f"product support target {target} collides with another generated file")
            continue
        generated_paths.add(target)
        generated_files.append(
            {
                "path": target,
                "source": source_name,
                "package_copy_from": package_copy_from,
                "package_copy_first": True,
                "mode": mode,
            }
        )
    smoke_tests.append(
        _python_syntax_check_command(
            '"$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/tools/status_report.py"'
        )
    )
    trusted_author_variables = _trusted_author_variables_for_generated_files(
        generated_files
    )

    if not merge_authority_lanes:
        warnings.append(
            f"{profile.profile_id}: profile has no merge-authority lanes; keep informational only"
        )
    if owner_surface["owner_login"] == OWNER_SURFACE_DEFAULTS["owner_login"]:
        warnings.append(
            "owner_surface.owner_login is unset; notify workflow will mention repository owner without assignment"
        )
    if owner_surface["status_issue"] == OWNER_SURFACE_DEFAULTS["status_issue"]:
        warnings.append(
            "owner_surface.status_issue is unset; weekly status workflow will skip until configured"
        )

    resolved_source_kind = source_kind or config_source_kind(config_path)
    # A packaged fallback resolves to a long absolute install path; display
    # the stable starter name instead so output stays portable.
    display_config_path = (
        PACKAGED_STARTER_CONFIG_NAME if resolved_source_kind == "packaged_starter" else config_path
    )
    has_root_config = root_adoption_config_present(repo_root)
    drift_hint = (
        setup_drift_next_step(profile_id=profile.profile_id)
        if resolved_source_kind == "packaged_starter" and has_root_config
        else ""
    )
    data = {
        "mode": "dry-run",
        "profile": {
            "id": profile.profile_id,
            "description": profile.description,
            "lanes": list(profile.lanes),
        },
        "config_source": {
            "kind": resolved_source_kind,
            "requested_path": display_config_path,
            "root_config_present": has_root_config,
        },
        "setup_drift_hint": drift_hint,
        "participant_selection": selection_changes,
        "transport_selection": (
            {"product": transport_selection[0], "transport": transport_selection[1]}
            if transport_selection is not None
            else None
        ),
        "labels": sorted(set(labels)),
        "workflows": workflows,
        "generated_files": generated_files,
        "required_secrets": sorted(required_secrets),
        "required_variables": sorted(required_variables),
        "human_automation_token": {
            "required": human_token_required or bool(builder_entries),
            "secret": owner_surface["dispatch_token_env"],
            "expires_var": owner_surface["dispatch_token_expires_var"],
            "scopes": list(HUMAN_AUTOMATION_TOKEN_SCOPES),
        },
        "builder_loop": {
            "enabled": bool(builder_entries),
            "builders": list(builders),
            "role_eligibility": builder_eligibility,
            "lanes": list(builder_entries),
            "ready_label": owner_surface["ready_label"],
            "owner_labels": json.loads(
                _dispatch_lanes_workflow_entry(
                    builder_entries,
                    owner_surface,
                    decision_authorities=decision_authority_list,
                )[
                    "build_loop_owner_labels_json"
                ]
            )
            if builder_entries
            else [],
            "wip_cap": owner_surface["builder_wip_cap"],
            "runner_labels": list(
                _lane_runner_label_items(owner_surface["lane_runner_labels"])
            ),
            "runner_enabled_var": owner_surface["lane_runner_enabled_var"],
        },
        "adoption_config": {
            "path": ADOPTION_CONFIG_PATH,
            "fields_to_edit": list(ADOPTION_CONFIG_FIELDS),
            "trusted_author_variables": list(trusted_author_variables),
            "pilot_doctor_command": "code-mower doctor --adoption --repo OWNER/REPO --json",
        },
        "repositories": _repository_entries(config),
        "additional_repositories": list(add_repositories),
        "audit": {
            "budget_usd": audit_settings.budget_usd,
            "budget_description": audit_settings.budget_description,
            "max_diff_bytes": audit_settings.max_diff_bytes,
            "max_diff_hard_limit_bytes": audit_settings.max_diff_hard_limit_bytes,
        },
        "merge_authority_lanes": merge_authority_lanes,
        "informational_lanes": informational_lanes,
        "merge_authority_excludes_author": json.loads(author_exclusion_json)["enabled"],
        "tracker": (
            "jira_cloud"
            if isinstance(config.get("tracker"), Mapping)
            and config["tracker"].get("kind") == "jira_cloud"
            else "github"
        ),
        "smoke_tests": smoke_tests,
        "warnings": warnings,
    }

    if graphify:
        data["optional_integrations"] = {"graphify": {
            "mode": "guidance_only",
            "package_spec": "graphifyy==0.9.58",
            "wheel_sha256": "e239803288e91c723d6e30540860bd6d5a1dc3f0914b9fc1104b0233e98aaeb8",
            "guidance": "https://github.com/codemower-ai/code-mower/blob/v1.4.1/docs/graphify-setup.md",
            "instructions": (
                "Acquire the exact wheel in a separate environment and verify its SHA-256 "
                "before installation. Review docs/graphify-setup.md and the containment "
                "requirements before any explicit code-only/no-cluster build. "
                "This selector installs, invokes and indexes nothing; it does not enable context."
            ),
        }}

    if resolved_source_kind == "packaged_starter":
        source_line = f"Config source: packaged starter ({display_config_path})"
    else:
        source_line = f"Config source: explicit repository config ({display_config_path})"
    lines = [
        "Code Mower init dry-run",
        f"Profile: {profile.profile_id}",
        f"Description: {profile.description}",
        source_line,
        "",
        "Selected lanes:",
    ]
    if drift_hint:
        lines.extend(["", f"Setup drift: {drift_hint}"])
    for lane_id, lane in selected_lanes.items():
        if lane.get("merge_authority"):
            role = "merge-authority"
        elif lane.get("informational"):
            role = "informational"
        else:
            role = "standard"
        lines.append(f"- {lane_id}: {lane['driver']} / {lane['provider']} ({role})")

    if graphify:
        guidance = data["optional_integrations"]["graphify"]
        lines.extend([
            "", "Optional Graphify setup (guidance only):",
            f"- separate-environment pin: {guidance['package_spec']}",
            f"- wheel SHA-256: {guidance['wheel_sha256']}",
            f"- {guidance['instructions']}",
            f"- setup guide: {guidance['guidance']}",
        ])

    lines.extend(["", "Labels to ensure:"])
    lines.extend(f"- {label}" for label in data["labels"])

    lines.extend(["", "Workflow files to render:"])
    if workflows:
        lines.extend(f"- {workflow['target']} ({workflow['lane']})" for workflow in workflows)
    else:
        lines.append("- none")

    lines.extend(["", "Generated file manifest:"])
    lines.extend(
        f"- {entry['path']} [{entry['source']}]" for entry in data["generated_files"]
    )

    lines.extend(["", "Editable adoption config:"])
    lines.append(
        f"- review {ADOPTION_CONFIG_PATH}, edit it for this repository, then commit it at the repo root"
    )
    lines.append("- fields to edit: " + ", ".join(ADOPTION_CONFIG_FIELDS))
    if data.get("tracker") == "jira_cloud":
        lines.append(
            "- Jira Cloud: review tracker.jira_cloud in code-mower.yml, verify with doctor --adoption, and keep writes_enabled: false until verified"
        )
    if trusted_author_variables:
        lines.append(
            "- trusted audit author variables: "
            + ", ".join(trusted_author_variables)
        )
    else:
        lines.append("- trusted audit author variables: none")
    lines.append("- verify: code-mower doctor --adoption --repo OWNER/REPO --json")
    if data.get("tracker") == "jira_cloud":
        lines.extend([
            "",
            "Work tracker:",
            "- kind: jira_cloud (optional Jira Cloud integration)",
            "- example configuration generated in code-mower.yml",
            "- doctor check: code-mower doctor --adoption --repo OWNER/REPO",
            "- mutation writes: disabled by default (writes_enabled: false)",
        ])

    lines.extend(["", "Configured repositories:"])
    if data["repositories"]:
        lines.extend(
            f"- {repo['slug']} (default branch: {repo['default_branch']})"
            for repo in data["repositories"]
        )
    else:
        lines.append("- none")
    if add_repositories:
        lines.extend(["", "Additional repository targets from --add-repo:"])
        lines.extend(f"- {slug}" for slug in add_repositories)

    lines.extend(["", "Audit limits:"])
    lines.append(f"- budget: {data['audit']['budget_description']}")
    lines.append(f"- max diff bytes: {data['audit']['max_diff_bytes']}")
    lines.append(
        f"- max diff hard limit bytes: {data['audit']['max_diff_hard_limit_bytes']}"
    )

    required_setup: list[str] = []
    token = data["human_automation_token"]
    if token["required"]:
        required_setup.append(
            f"create human automation token secret {token['secret']} and "
            f"expiry variable {token['expires_var']} (YYYY-MM-DD or never)"
        )
    if merge_authority_lanes:
        required_setup.extend(
            [
                "enable repository auto-merge "
                "(`gh api -X PATCH repos/OWNER/REPO -f allow_auto_merge=true`)",
                "require `code-mower/gate` from Any source "
                "(API checks[].app_id: null), not GitHub Actions "
                "(app_id: 15368)",
            ]
        )
    if required_setup:
        lines.extend(["", "Required setup next steps:"])
        lines.extend(f"- {step}" for step in required_setup)

    if builder_entries:
        lines.extend(["", "Builder loop:"])
        lines.append(f"- ready label: {owner_surface['ready_label']}")
        lines.append(f"- owner labels skipped: {', '.join(data['builder_loop']['owner_labels'])}")
        lines.append(f"- per-lane WIP cap: {owner_surface['builder_wip_cap']}")
        lines.append(f"- dispatch token secret: {owner_surface['dispatch_token_env']}")
        lines.append(f"- token expiry variable: {owner_surface['dispatch_token_expires_var']}")
        if mac_runner_entries:
            lines.append(
                f"- Mac runner variable: {owner_surface['lane_runner_enabled_var']}=true"
            )
            lines.append(
                "- Mac runner labels: "
                + ", ".join(data["builder_loop"]["runner_labels"])
            )
        for entry in builder_entries:
            lines.append(
                "- {lane}: {label} -> {dispatch_label}, docs/{doc}, audits: {audits}".format(
                    lane=entry["lane"],
                    label=entry["builder_label"],
                    dispatch_label=entry["dispatch_label"],
                    doc=entry["doc"],
                    audits=entry["audit_labels_display"],
                )
            )

    if merge_authority_lanes:
        lines.extend(
            [
                "",
                "Branch protection:",
                "- require `code-mower/gate` from Any source "
                "(API checks[].app_id: null), not GitHub Actions "
                "(app_id: 15368)",
                "- inspect: gh api repos/OWNER/REPO/branches/main/protection/required_status_checks",
            ]
        )

    lines.extend(["", "Required secrets/PAT fallbacks:"])
    if data["required_secrets"]:
        lines.extend(f"- {secret}" for secret in data["required_secrets"])
    else:
        lines.append("- none beyond GITHUB_TOKEN")

    lines.extend(["", "Required repository variables:"])
    if data["required_variables"]:
        lines.extend(f"- {variable}" for variable in data["required_variables"])
    else:
        lines.append("- none")

    lines.extend(["", "Human automation token:"])
    if token["required"]:
        lines.append(f"- secret: {token['secret']}")
        lines.append(f"- expiry variable: {token['expires_var']} (YYYY-MM-DD or never)")
        lines.append("- scopes: " + "; ".join(token["scopes"]))
        lines.append(
            f"- setup: gh secret set {token['secret']} && "
            f"gh variable set {token['expires_var']} --body YYYY-MM-DD"
        )
    else:
        lines.append("- not required for this profile")

    lines.extend(["", "Smoke tests after render:"])
    lines.extend(f"- {test}" for test in smoke_tests)

    if warnings:
        lines.extend(["", "Warnings:"])
        lines.extend(f"- {warning}" for warning in warnings)

    return RenderedPlan(text="\n".join(lines) + "\n", data=data)


def _has_legacy_init_options(args: argparse.Namespace) -> bool:
    legacy_values = (
        args.profile,
        args.participants,
        args.builders,
        args.set_transport,
        args.tracker,
        args.repo,
        args.cloud_package_spec,
        args.reusable_gate_ref,
        args.use_github_app_token,
        args.context_connection,
        args.context_required,
        args.actionlint_bin,
    )
    return bool(
        args.legacy_v1
        or any(value is not None for value in legacy_values)
        or args.easy
        or args.packaged_starter
        or args.interactive
        or args.jira
        or args.add_repo
        or args.cloud_audit_ubuntu
        or args.graphify
        or args.without_context
        or args.no_agent_rules
        or args.skip_actionlint
        or args.skip_github_labels
    )


def _init_v2(args: argparse.Namespace) -> None:
    from code_mower import onboarding_v2, upgrade

    if args.apply and args.dry_run:
        raise ValueError("choose either --dry-run or --apply")
    if args.legacy_v1:
        raise ValueError("--legacy-v1 is incompatible with --v2, --zero-workflow, --thin or --preset")
    if args.thin and args.zero_workflow:
        raise ValueError("--thin is incompatible with --zero-workflow")
    if args.config is not None or _has_legacy_init_options(args):
        raise ValueError("legacy init options and custom configs are incompatible with --v2, --zero-workflow, --thin or --preset")
    repo_root = Path.cwd().resolve()
    env = onboarding_v2.detect_repo_environment(repo_root)
    preset = args.preset or onboarding_v2.prompt_preset_selection(
        default="team", output=sys.stderr, is_interactive=False if args.json else None,
    )
    workflow_mode = "thin" if args.thin else "zero_workflow"
    plan = onboarding_v2.build_zero_guesswork_plan(env, preset=preset, workflow_mode=workflow_mode)
    mode = "apply" if args.apply else "dry-run"
    workflows = [path for path, _ in plan.workflows_to_write]
    written = []
    if args.apply:
        raw_target = repo_root if args.output_dir is None else Path(args.output_dir).expanduser()
        if raw_target.is_symlink() or (not raw_target.is_absolute() and any(p.is_symlink() for p in raw_target.parents)):
            raise ValueError(f"refusing symlink at output directory: {raw_target}")
        target = raw_target.resolve()
        files = [(plan.policy_path, plan.policy_yml), *plan.workflows_to_write]
        created_dirs: list[Path] = []
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            for path, _ in files:
                if not path.isprintable() or re.match(r"^[a-zA-Z]:", path):
                    raise ValueError(f"unsafe output path: {path!r}")
                dest = upgrade._validate_managed_path(target, path)
                if dest.exists():
                    raise ConfigError(f"refusing to overwrite existing {path}; remove it or choose a fresh --output-dir")
            for path, content in files:
                dest = upgrade._validate_managed_path(target, path)
                missing = []
                for parent in dest.parents:
                    if parent.exists():
                        break
                    missing.append(parent)
                for parent in reversed(missing):
                    parent.mkdir()
                    created_dirs.append(parent)
                fd = os.open(dest, flags, 0o644)
                written.append(path)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(content)
        except BaseException as exc:
            for path in reversed(written):
                with suppress(OSError, upgrade.UpgradeError):
                    upgrade._validate_managed_path(target, path).unlink()
            for parent in reversed(created_dirs):
                with suppress(OSError):
                    parent.rmdir()
            if isinstance(exc, upgrade.UpgradeError):
                raise ConfigError(str(exc)) from exc
            raise
    if args.json:
        print(json.dumps({**plan.to_dict(), "schema": "code_mower.initV2.v1", "mode": mode,
                          "workflows_to_write": workflows, "written_files": written, "environment": env.to_dict()}, indent=2))
        return
    print(f"Code Mower init ({mode})  preset={plan.preset}  workflow_mode={plan.workflow_mode}")
    print(f"{'Wrote' if args.apply else 'Preview'} {plan.policy_path} ({len(plan.policy_yml.splitlines())} lines)")
    if not args.apply:
        print(plan.policy_yml.rstrip())
    print(f"Workflows to write ({len(workflows)}):", *workflows)
    print(f"Workflows to prune manually ({len(plan.workflows_to_prune)}):", *plan.workflows_to_prune)
    for index, step in enumerate(plan.next_steps, 1):
        print(f"{index}. {step}")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["auth"]:
        return _auth_main(argv[1:])

    parser = argparse.ArgumentParser(
        prog="code-mower init",
        description=__doc__,
        epilog=(
            "Cold-adopter quickstart (<5 min): "
            "code-mower replay --last 5 (optional; sends local commit diffs to configured reviewer CLIs) "
            "-> code-mower init --apply -> code-mower smoke. "
            "Pass --legacy-v1 (deprecated in v2.2.0) for legacy v1 multi-workflow scaffolding."
        ),
    )
    # Defaulted after parsing so that an explicit positional selection stays
    # distinguishable from the default even when it names the same file.
    parser.add_argument("config", nargs="?", default=None)
    parser.add_argument(
        "--v2",
        action="store_true",
        help="explicitly select v2 onboarding (.code-mower/policy.yml only by default; pass --thin for a thin caller)",
    )
    parser.add_argument(
        "--zero-workflow",
        action="store_true",
        help="use v2 onboarding without GitHub Actions workflows (default on clean repos)",
    )
    parser.add_argument(
        "--thin",
        action="store_true",
        help="emit the thin reusable .github/workflows/code-mower.yml caller alongside .code-mower/policy.yml",
    )
    parser.add_argument(
        "--legacy-v1",
        action="store_true",
        help=(
            "deprecated in v2.2.0: opt into legacy v1 multi-workflow scaffolding "
            "(code-mower.yml + .github/workflows/*); prefer v2 .code-mower/policy.yml "
            "via `code-mower init --v2 --apply`"
        ),
    )
    parser.add_argument(
        "--preset",
        choices=("solo", "team", "regulated"),
        default=None,
        help="choose a v2 policy preset (zero-workflow .code-mower/policy.yml by default; pass --thin to also write a thin caller)",
    )
    parser.add_argument("--profile", default=None)
    parser.add_argument(
        "--with", dest="participants", metavar="PARTICIPANTS",
        help="select participants, for example claude,codex,devin; saves session defaults",
    )
    parser.add_argument(
        "--graphify", action="store_true",
        help="show opt-in separate-environment Graphify acquisition/pin guidance only; no install, indexing or context activation",
    )
    parser.add_argument('--context-connection', help='Select an optional generic context reference; stores no account or credentials')
    context_mode = parser.add_mutually_exclusive_group()
    context_mode.add_argument('--context-required', dest='context_required', action='store_true', default=None,
                              help='Require context for dependent work and independent review')
    context_mode.add_argument('--context-optional', dest='context_required', action='store_false',
                              help='Allow an explicitly unavailable context input to continue ordinary work')
    parser.add_argument('--without-context', action='store_true', help='Remove context selection from generated setup')
    parser.add_argument(
        "--set-transport", dest="set_transport", metavar="PRODUCT=TRANSPORT",
        help=(
            "replace one product's transport, for example devin=devin_cli, keeping "
            "every other participant and profile lane; the saved selection is "
            "repository-wide, so every profile selecting that product moves with it; "
            "previews unless --apply stages a generated tree under --output-dir"
        ),
    )
    parser.add_argument(
        "--interactive", action="store_true",
        help="choose participants with a checkbox menu; previews setup unless --apply is set",
    )
    parser.add_argument(
        "--builders",
        metavar="LANES",
        help=(
            "render the build-loop dispatcher for comma-separated builder lanes "
            "(for example: codex,claude,cursor); defaults to --dry-run when no mode "
            "is set and to the packaged starter config when the checkout has no "
            "code-mower.yml"
        ),
    )
    parser.add_argument(
        "--easy",
        action="store_true",
        help=(
            "safe first-run and upgrade alias defaulting to --dry-run (uses --profile "
            "recommended on fresh installs while preserving an explicit --profile or "
            "detected thin-caller profile); combine with --apply to write generated output"
        ),
    )
    parser.add_argument(
        "--packaged-starter",
        action="store_true",
        help=(
            "render from the maintained packaged starter config, wherever this "
            "installation keeps it; keeps the selected --profile and ignores "
            "cwd-local config files"
        ),
    )
    parser.add_argument("--dry-run", action="store_true", help="render the init plan")
    parser.add_argument("--apply", action="store_true", help="write generated files to --output-dir")
    tracker_group = parser.add_mutually_exclusive_group()
    tracker_group.add_argument(
        "--jira",
        action="store_true",
        help=(
            "include optional Jira Cloud tracker configuration in "
            "generated code-mower.yml (defaults to GitHub-only)"
        ),
    )
    tracker_group.add_argument(
        "--tracker",
        choices=("github", "jira_cloud"),
        default=None,
        help="work-tracker kind (default: github)",
    )
    parser.add_argument(
        "--add-repo",
        action="append",
        default=[],
        metavar="OWNER/REPO",
        help=(
            "append a sibling repository target to the rendered plan without "
            "editing code-mower.yml; repeat for multiple repos"
        ),
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="safe output directory for --apply mode",
    )
    parser.add_argument(
        "--actionlint-bin",
        default=None,
        help="actionlint executable used to validate generated workflows during --apply",
    )
    parser.add_argument(
        "--skip-actionlint",
        action="store_true",
        help="write generated workflows without actionlint validation",
    )
    parser.add_argument(
        "--skip-github-labels",
        action="store_true",
        help=(
            "with --apply label setup, do not create missing GitHub labels in "
            "the target repo via gh; --dry-run lists labels without mutating GitHub"
        ),
    )
    parser.add_argument(
        "--repo",
        metavar="OWNER/REPO",
        help=(
            "explicit GitHub repository for --apply label creation; "
            "defaults to the current checkout's origin remote"
        ),
    )
    parser.add_argument("--no-agent-rules", action="store_true", help="skip generating canonical .code-mower/AGENT_RULES.md")
    parser.add_argument("--cloud-audit-ubuntu", action="store_true", help="include opt-in GitHub-hosted ubuntu-latest cloud audit workflow")
    parser.add_argument("--cloud-package-spec", default=None, metavar="SPEC", help="pinned code-mower spec for --cloud-audit-ubuntu")
    parser.add_argument("--reusable-gate-ref", default=None, metavar="REF", help="emit thin reusable workflow_call gate pinned to a 40-hex SHA or SemVer tag vX.Y.Z")
    app_token_group = parser.add_mutually_exclusive_group()
    app_token_group.add_argument("--use-github-app-token", dest="use_github_app_token", action="store_true", default=None, help="forward CODE_MOWER_APP_ID/CODE_MOWER_APP_PRIVATE_KEY to the thin reusable gate")
    app_token_group.add_argument("--no-use-github-app-token", dest="use_github_app_token", action="store_false", help="disable CODE_MOWER_APP_ID/CODE_MOWER_APP_PRIVATE_KEY forwarding in the thin reusable gate")
    parser.add_argument("--json", action="store_true", help="emit dry-run plan as JSON")
    args = parser.parse_args(argv)

    explicit_v2 = bool(args.v2 or args.zero_workflow or args.thin or args.preset is not None)
    has_root_config = root_adoption_config_present()
    default_v2 = (
        not explicit_v2
        and args.config is None
        and not has_root_config
        and not _has_legacy_init_options(args)
    )
    if explicit_v2 or default_v2:
        try:
            _init_v2(args)
            return 0
        except (ValueError, ConfigError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    if args.output_dir is None:
        args.output_dir = DEFAULT_APPLY_OUTPUT_DIR
    explicit_config = args.config is not None
    if args.config is None:
        # Easy mode and --legacy-v1 preserve an existing repository's tracked
        # code-mower.yml instead of silently switching back to starter defaults.
        args.config = (
            ADOPTION_CONFIG_PATH
            if (args.easy or args.legacy_v1) and has_root_config and not args.packaged_starter
            else PACKAGED_STARTER_CONFIG_NAME
        )

    if args.easy or args.legacy_v1:
        if not args.dry_run and not args.apply:
            args.dry_run = True
    if args.packaged_starter and explicit_config:
        # Two contradictory explicit selections. Ignoring either one would render
        # from a configuration the caller did not ask for, so neither is guessed.
        print(
            "error: --packaged-starter selects the maintained packaged starter; "
            f"remove it or the explicit config {args.config!r}",
            file=sys.stderr,
        )
        return 1
    if args.builders and not args.dry_run and not args.apply:
        args.dry_run = True
    if (args.profile == THIN_PROFILE_ID or args.graphify or args.cloud_audit_ubuntu or args.interactive or args.participants is not None or args.set_transport is not None
            or args.context_connection is not None
            or args.context_required is not None or args.without_context) and not args.dry_run and not args.apply:
        args.dry_run = True
    if args.apply and args.dry_run:
        print("error: choose either --dry-run or --apply", file=sys.stderr)
        return 1
    if not args.dry_run and not args.apply:
        print("error: choose --dry-run or --apply", file=sys.stderr)
        return 1

    try:
        label_repo_override = (
            _normalize_repo_slug(args.repo, option="--repo") if args.repo else None
        )
        builder_lanes = _parse_builder_lanes(args.builders)
        builder_mention_overrides = _builder_mention_overrides(args.builders)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    try:
        if args.packaged_starter:
            # The explicit selector names the maintained package resource, so no
            # cwd-local file named like the starter can stand in for it.
            config_source = code_mower_package.packaged_starter_config_path()
            packaged_fallback = True
        else:
            config_source = _resolve_config_path(args.config)
            # An explicitly supplied local file keeps its identity even when its
            # basename matches the starter; only a resolved packaged fallback
            # counts as the packaged starter.
            packaged_fallback = config_source != Path(args.config)
        if args.apply and packaged_fallback and has_root_config and not args.packaged_starter:
            print(
                "error: "
                + implicit_starter_apply_error(
                    profile_id=args.profile or "recommended", output_dir=args.output_dir
                ),
                file=sys.stderr,
            )
            return 1
        rendered_config_path = (
            str(config_source) if packaged_fallback else args.config
        )
        config, added_repos = config_with_added_repositories(
            load_config(config_source),
            tuple(args.add_repo),
        )
        selected_participants = (
            code_mower_participants.parse_participants(args.participants)
            if args.participants is not None else None
        )
        participant_transports = (
            code_mower_participants.selected_transports(tuple(args.participants.split(",")))
            if args.participants is not None else {}
        )
        effective_profile = _resolve_effective_profile_id(
            config,
            args.profile,
            _detect_existing_reusable_gate(Path.cwd()),
        )
        if args.interactive:
            picker_cfg = _ensure_thin_profile_in_config(config)[0] if effective_profile == THIN_PROFILE_ID else config
            selected_participants = code_mower_participants.pick_participants(
                selected_participants or code_mower_participants.picker_initial_participants(
                    picker_cfg, profile=effective_profile,
                ),
            )
        if selected_participants is not None:
            selected_participants = tuple(
                participant_transports.get(name, name) for name in selected_participants
            )
        transport_selection = (
            code_mower_participants.parse_transport_selection(args.set_transport)
            if args.set_transport is not None else None
        )
        tracker_choice = "jira_cloud" if args.jira else args.tracker
        plan = render_init_plan(
            config,
            profile_id=effective_profile,
            config_path=rendered_config_path,
            add_repositories=added_repos,
            builders=builder_lanes,
            builder_mention_overrides=builder_mention_overrides,
            repo_root=Path.cwd(),
            source_kind="packaged_starter" if packaged_fallback else "explicit_repository_config",
            participants=selected_participants,
            transport_selection=transport_selection,
            tracker=tracker_choice,
            context_connection=args.context_connection,
            context_required=args.context_required,
            without_context=args.without_context,
            graphify=args.graphify,
            include_agent_rules=not args.no_agent_rules,
            reusable_gate_ref=args.reusable_gate_ref,
            use_github_app_token=args.use_github_app_token,
            cloud_audit_ubuntu=args.cloud_audit_ubuntu,
            cloud_package_spec=args.cloud_package_spec,
        )
        label_repo = ""
        should_ensure_github_labels = bool(
            args.apply
            and not args.skip_github_labels
            and (builder_lanes or args.add_repo or label_repo_override)
        )
        if should_ensure_github_labels:
            label_repo = _target_repo_slug_for_labels(
                Path.cwd(),
                explicit_repo=label_repo_override,
            )
            if not label_repo:
                raise ConfigError(
                    "target GitHub repository could not be determined from "
                    "the current checkout; rerun from a GitHub checkout, "
                    "pass --repo OWNER/REPO, or pass --skip-github-labels"
                )
        apply_result = (
            apply_init_plan(
                plan,
                Path(args.output_dir),
                actionlint_bin=(
                    None
                    if args.skip_actionlint
                    else (args.actionlint_bin if args.actionlint_bin is not None else "actionlint")
                ),
            )
            if args.apply
            else None
        )
        if apply_result is not None and should_ensure_github_labels:
            github_labels = ensure_github_labels(
                plan.data["labels"],
                repo=label_repo,
            )
            apply_result = {
                **apply_result,
                "github_labels": github_labels,
            }
    except ConfigError as exc:
        print(_init_config_error_message(exc, config_arg=args.config), file=sys.stderr)
        return 1

    print(LEGACY_V1_DEPRECATION_WARNING, file=sys.stderr)
    if args.json:
        print(json.dumps(apply_result or plan.data, indent=2, sort_keys=True))
    elif apply_result:
        print(f"Code Mower init apply wrote {len(apply_result['written_files'])} files")
        print(f"Output: {apply_result['output_dir']}")
        actionlint_result = apply_result.get("actionlint")
        if isinstance(actionlint_result, Mapping) and actionlint_result.get("status") == "skipped":
            print(f"Warning: skipped actionlint: {actionlint_result.get('reason')}")
        if apply_result["placeholder_files"]:
            print("Placeholders:")
            for path in apply_result["placeholder_files"]:
                print(f"- {path}")
        if apply_result.get("warnings"):
            print("Warnings:")
            for warning in apply_result["warnings"]:
                print(f"- {warning}")
        if args.builders:
            print("Builder loop next steps:")
            token = plan.data["human_automation_token"]
            print(f"- set secret {token['secret']}")
            print(f"- set variable {token['expires_var']} (YYYY-MM-DD or never)")
            builder_loop = plan.data["builder_loop"]
            print(f"- set variable CODE_MOWER_MAX_WIP or use default {builder_loop['wip_cap']}")
            if builder_loop["runner_enabled_var"] in plan.data["required_variables"]:
                print(f"- set variable {builder_loop['runner_enabled_var']}=true after the Mac runner is ready")
        if args.jira or args.tracker == "jira_cloud":
            print("Jira Cloud next steps:")
            print("- review tracker.jira_cloud in code-mower.yml with your Jira site URL, cloud ID, and project ID")
            print("- store credentials in JIRA_API_EMAIL and JIRA_API_TOKEN (or macOS Keychain via JIRA_KEYCHAIN_SERVICE)")
            print("- run code-mower doctor --adoption to verify read-only readiness before enabling writes")
        label_result = apply_result.get("github_labels")
        if isinstance(label_result, Mapping):
            label_repo = label_result.get("repo")
            label_scope = f" for {label_repo}" if label_repo else ""
            if label_result.get("status") == "passed":
                print(
                    f"GitHub labels{label_scope}: "
                    f"{len(label_result.get('created', []))} created, "
                    f"{len(label_result.get('existing', []))} already present"
                )
            else:
                print(
                    f"Warning: GitHub labels{label_scope} not fully ensured: "
                    f"{label_result.get('reason') or label_result.get('failed')}"
                )
    else:
        print(plan.text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
