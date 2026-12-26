#!/usr/bin/env python3
"""Render the next Code Mower actions after first-run setup."""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
from pathlib import Path
from typing import Any, Mapping

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if __package__ in {None, "", "tools"}:
    from code_mower import __version__ as CODE_MOWER_VERSION
    from code_mower.calibration.arms import DEFAULT_CLI_LANES
    from code_mower.provider_capabilities import devin_lane_transport_name
    from tools import code_mower_package
    from tools.code_mower_config import ConfigError, load_config
    try:
        from tools import code_mower_versioning
    except ImportError:  # pragma: no cover - package-installed fallback.
        from code_mower import versioning as code_mower_versioning
else:  # pragma: no cover - exercised after package extraction.
    from . import __version__ as CODE_MOWER_VERSION
    from .calibration.arms import DEFAULT_CLI_LANES
    from .provider_capabilities import devin_lane_transport_name
    from . import package as code_mower_package
    from .config import ConfigError, load_config
    from . import versioning as code_mower_versioning


DEFAULT_PROVIDER_TEMPLATES = code_mower_package.DEFAULT_PROVIDER_TEMPLATES
DEFAULT_PROFILE = "recommended"
PUBLIC_REPO_URL = code_mower_versioning.PUBLIC_REPO_URL
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
PR_NUMBER_RE = re.compile(r"^[1-9][0-9]*$")
REQUEST_LABEL_RE = re.compile(r"^needs-[A-Za-z0-9][A-Za-z0-9_-]*-(audit|review)$")


def _as_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    raise ConfigError(f"{name} must be a mapping")


def _profile_lanes(templates: Mapping[str, Any], profile_id: str) -> tuple[str, ...]:
    profiles = _as_mapping(templates.get("profiles"), "profiles")
    profile = profiles.get(profile_id)
    if not isinstance(profile, Mapping):
        available = ", ".join(sorted(str(key) for key in profiles)) or "none"
        raise ConfigError(f"unknown profile {profile_id!r}; available profiles: {available}")
    lanes = profile.get("lanes", [])
    if not isinstance(lanes, list):
        raise ConfigError(f"profile {profile_id!r} lanes must be a list")
    return tuple(str(lane) for lane in lanes)


def _lane_catalog(templates: Mapping[str, Any]) -> Mapping[str, Mapping[str, Any]]:
    catalog = _as_mapping(templates.get("provider_templates"), "provider_templates")
    result: dict[str, Mapping[str, Any]] = {}
    for lane_id, lane in catalog.items():
        if isinstance(lane, Mapping):
            result[str(lane_id)] = lane
    return result


def _lane_classes(
    lanes: tuple[str, ...],
    catalog: Mapping[str, Mapping[str, Any]],
) -> dict[str, tuple[str, ...]]:
    merge_gating: list[str] = []
    informational: list[str] = []
    paid_or_manual: list[str] = []
    local_or_cli: list[str] = []
    for lane_id in lanes:
        lane = catalog.get(lane_id, {})
        if lane.get("merge_authority"):
            merge_gating.append(lane_id)
        if lane.get("informational"):
            informational.append(lane_id)
        if lane.get("spend_policy") == "paid" or lane.get("trigger_policy") == "manual":
            paid_or_manual.append(lane_id)
        if lane.get("driver") in {"local_cli", "api_model"}:
            local_or_cli.append(lane_id)
    return {
        "merge_gating": tuple(merge_gating),
        "informational": tuple(informational),
        "paid_or_manual": tuple(paid_or_manual),
        "local_or_cli": tuple(local_or_cli),
    }


def _request_label(lane_id: str, lane: Mapping[str, Any]) -> str:
    labels = lane.get("labels", {})
    if isinstance(labels, Mapping) and labels.get("needs"):
        label = str(labels["needs"])
        if not REQUEST_LABEL_RE.fullmatch(label):
            raise ConfigError(f"request label is not shell-safe: {label!r}")
        return label
    lane_type = str(lane.get("type") or "audit")
    stem = lane_id
    if stem.endswith("_audit"):
        stem = stem[: -len("_audit")]
    if stem.endswith("_review"):
        stem = stem[: -len("_review")]
    suffix = "review" if lane_type == "review" else "audit"
    label = f"needs-{stem.replace('_', '-')}-{suffix}"
    if not REQUEST_LABEL_RE.fullmatch(label):
        raise ConfigError(f"generated request label is not shell-safe: {label!r}")
    return label


def _validate_repo_and_pr(repo: str, pr: str) -> None:
    if not GITHUB_REPO_RE.fullmatch(repo):
        raise ConfigError(
            "repo must be a GitHub OWNER/REPO slug containing only letters, "
            "numbers, '.', '_', or '-'"
        )
    if not PR_NUMBER_RE.fullmatch(pr):
        raise ConfigError("pr must be a positive numeric pull request number")


def current_public_tag(version: str = CODE_MOWER_VERSION) -> str:
    """Return the GitHub release tag for the current package version."""

    return code_mower_versioning.release_tag_for_version(version)


def current_alpha_package_spec(version: str = CODE_MOWER_VERSION) -> str:
    """Return the documented installable package spec for public users."""

    return code_mower_versioning.public_package_spec(version, repo_url=PUBLIC_REPO_URL)


def _starter_profiles() -> frozenset[str]:
    try:
        starter = load_config(code_mower_package.packaged_starter_config_path())
    except (OSError, ConfigError):
        return frozenset()
    profiles = starter.get("profiles")
    return frozenset(str(key) for key in profiles) if isinstance(profiles, Mapping) else frozenset()


def build_next_steps(
    templates: Mapping[str, Any],
    *,
    profile: str = DEFAULT_PROFILE,
    repo: str = "owner/repo",
    pr: str = "123",
    advanced: bool = False,
    config_path: str | None = None,
    config: Mapping[str, Any] | None = None,
    provider_templates_path: str | None = None,
) -> Mapping[str, Any]:
    _validate_repo_and_pr(repo, pr)
    quoted_repo = shlex.quote(repo)
    lanes = _profile_lanes(templates, profile)
    catalog = _lane_catalog(templates)
    if any(lane not in catalog for lane in lanes):
        raise ConfigError("selected profile contains an unknown reviewer lane")
    classes = _lane_classes(lanes, catalog)
    audit_lanes = lanes
    audit_labels = [_request_label(lane, catalog.get(lane, {})) for lane in audit_lanes]
    first_audit_label = audit_labels[0] if audit_labels else None
    calibration_lanes = [
        lane.replace("_", "-")
        for lane in lanes
        if lane in (*DEFAULT_CLI_LANES, "local_llm")
    ]
    alpha_package_spec = shlex.quote(current_alpha_package_spec())
    quoted_profile = shlex.quote(profile)
    templates_flag = (
        f" --provider-templates {shlex.quote(provider_templates_path)}"
        if provider_templates_path
        else ""
    )
    providers_list_command = f"code-mower providers{templates_flag} list"
    can_pass_profile = bool(config_path) or (
        not provider_templates_path and profile in _starter_profiles()
    )
    starter_catalog_incompatible = bool(
        provider_templates_path
        and not config_path
        and not {"codex", "claude_audit"}.issubset(catalog)
    )
    doctor_starter_flag = (
        " --packaged-starter" if (provider_templates_path and not config_path) else ""
    )
    doctor_templates_flag = "" if starter_catalog_incompatible else templates_flag
    doctor_why_suffix = ""
    if config_path:
        config_arg = shlex.quote(config_path)
        plan_step = {
            "id": "render-easy-config",
            "title": "Inspect the saved repository configuration plan",
            "command": f"code-mower config plan {config_arg}",
            "why": (
                "Shows the selected repositories, lanes, and labels from the saved "
                "configuration without mutating the repository."
            ),
        }
        apply_step = {
            "id": "write-reviewable-config",
            "title": "Validate the saved configuration policy",
            "command": f"code-mower policy validate --config {config_arg}",
            "why": (
                "Validates the saved configuration fail-closed without overwriting "
                "your selected reviewer lanes."
            ),
        }
        doctor_command = (
            f"code-mower doctor {config_arg} --profile {quoted_profile}"
            f"{templates_flag} --probe-runtime --json"
        )
    else:
        if set(lanes) == {"codex", "claude_audit"}:
            init_preset = profile if profile in {"solo", "team", "regulated"} else "team"
            plan_step = {
                "id": "render-easy-config",
                "title": "Render the starter policy plan",
                "command": (
                    f"code-mower init --preset {init_preset} "
                    "--dry-run --output-dir .code-mower.generated"
                ),
                "why": (
                    "Previews the starter .code-mower/policy.yml and docs/SECURITY.md "
                    "without mutating the repository."
                ),
            }
            apply_step = {
                "id": "write-reviewable-config",
                "title": "Write generated setup files to a reviewable directory",
                "command": (
                    f"code-mower init --preset {init_preset} "
                    "--apply --output-dir .code-mower.generated"
                ),
                "why": (
                    "Creates starter files in .code-mower.generated for review before "
                    "installing them in the repository."
                ),
            }
        else:
            plan_step = {
                "id": "render-easy-config",
                "title": "Inspect available reviewer lanes for this profile",
                "command": providers_list_command,
                "why": (
                    "`code-mower init` only scaffolds starter codex/claude lanes; "
                    f"review the provider catalog for profile `{profile}` before "
                    "updating your repository configuration."
                ),
            }
            if lanes:
                apply_step = {
                    "id": "write-reviewable-config",
                    "title": "Inspect the selected lane configuration",
                    "command": f"code-mower providers{templates_flag} show {shlex.quote(lanes[0])}",
                    "why": (
                        "Shows the selected provider template details without creating a "
                        "conflicting config or overwriting selected reviewer lanes."
                    ),
                }
            else:
                apply_step = {
                    "id": "write-reviewable-config",
                    "title": "Review available provider templates before configuring lanes",
                    "command": providers_list_command,
                    "why": (
                        "No reviewer lanes are currently selected; inspect available "
                        "providers before creating or updating a repository configuration."
                    ),
                }
        if profile != DEFAULT_PROFILE and can_pass_profile:
            doctor_command = (
                f"code-mower doctor --adoption --profile {quoted_profile} "
                f"--repo {quoted_repo}{doctor_templates_flag} --json"
            )
        else:
            doctor_command = (
                f"code-mower doctor --adoption{doctor_starter_flag} "
                f"--repo {quoted_repo}{doctor_templates_flag} --json"
            )
            if profile != DEFAULT_PROFILE or not can_pass_profile:
                doctor_why_suffix = (
                    " Runs against the starter configuration rather than custom "
                    f"profile `{profile}` until a repository config defines it."
                )

    steps: list[dict[str, Any]] = [
        plan_step,
        apply_step,
        {
            "id": "doctor-easy",
            "title": "Verify first-run readiness",
            "command": doctor_command,
            "why": (
                "Checks GitHub auth, Python, provider catalog coverage, CLI "
                "availability, token env, optional cloud-token setup, Actions "
                "cost traps, and harmless runtime probes."
                + doctor_why_suffix
            ),
        },
        {
            "id": "first-audit",
            "title": "Request the selected peer audits on your setup PR",
            "command": (
                f"gh pr edit {pr} --repo {repo} "
                + " ".join(f"--add-label {label}" for label in audit_labels)
            ),
            "why": (
                "After reviewing and installing the generated files, request the selected "
                "reviewers. For the first setup PR, follow the first-audit guide to run "
                "the local wrappers against a separate PR-head checkout; labels alone "
                "cannot start workflows that have not landed yet. Merge manually only "
                "after current-head peer audits and normal CI are clean."
            ),
            "guide": f"{PUBLIC_REPO_URL}/blob/{current_public_tag()}/docs/try-in-10-minutes.md",
            "lanes": list(audit_lanes),
            "label": first_audit_label,
            "labels": audit_labels,
        },
        {
            "id": "lanes-status",
            "title": "Inspect the PR audit and gate state",
            "command": f"code-mower lanes status --repo {repo}",
            "why": "Shows reviewer evidence, pending checks, and the next operator action.",
        },
        {
            "id": "productivity-report",
            "title": "Inspect the available local review evidence",
            "command": f"code-mower productivity report --repo {repo}",
            "why": (
                "Summarizes local review activity and known spend. A fresh repository "
                "may have no recorded history yet; missing data remains unknown."
            ),
        },
    ]

    if not audit_lanes:
        steps[3] = {
            "id": "choose-reviewers",
            "title": "Inspect available independent reviewers",
            "command": providers_list_command,
            "why": "This selection has no configured reviewer lanes. Select reviewers or establish a manual independent review process before merging.",
        }

    # A lane is Devin because of what it declares, so a valid custom-named lane
    # receives the same readiness step as the canonical ones.
    policy_config = config if config is not None else templates
    devin_lanes = [
        lane
        for lane in lanes
        if devin_lane_transport_name(lane, catalog.get(lane, {}), config=policy_config)
        is not None
    ]
    if devin_lanes:
        devin_command = "code-mower doctor"
        devin_why_suffix = ""
        if config_path:
            devin_command += f" {shlex.quote(config_path)}"
        elif provider_templates_path:
            devin_command += f" --adoption{doctor_starter_flag}"
        if config_path or not provider_templates_path or can_pass_profile:
            devin_command += f" --profile {quoted_profile}"
        else:
            devin_why_suffix = (
                f" Profile-specific Devin checks for `{profile}` require a "
                "saved repository config defining that profile."
            )
        devin_command += f"{doctor_templates_flag} --devin --repo {quoted_repo} --json"
        steps.append(
            {
                "id": "devin-readiness",
                "title": "Check the optional Devin posture before assigning work",
                "command": devin_command,
                "why": (
                    "Reports which Devin transport is selected, whether that posture uses "
                    "the local Devin CLI login or hosted service-user credentials with an "
                    "exact repository acknowledgement, which create/view/manage "
                    "permissions the owner must grant, and which capabilities are "
                    "unavailable. Identities and credential values are never reported."
                    + devin_why_suffix
                ),
                "lanes": devin_lanes,
            }
        )

    if advanced:
        steps.extend(
            _advanced_steps(
                repo=repo,
                quoted_repo=quoted_repo,
                package_spec=alpha_package_spec,
                calibration_lanes=calibration_lanes,
                informational_lanes=list(classes["informational"]),
            )
        )

    return {
        "schema": "code_mower.nextSteps.v1",
        "profile": profile,
        "lanes": list(lanes),
        "lane_classes": {key: list(value) for key, value in classes.items()},
        "advanced": advanced,
        "advanced_command": (
            f"code-mower next-steps --profile {quoted_profile} --repo {quoted_repo} "
            f"--pr {pr} --advanced"
            + (f" --config {shlex.quote(config_path)}" if config_path else templates_flag)
        ),
        "steps": steps,
    }


def _advanced_steps(
    *,
    repo: str,
    quoted_repo: str,
    package_spec: str,
    calibration_lanes: list[str],
    informational_lanes: list[str],
) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = [
        {
            "id": "wrapper-rehearsal",
            "title": "Compare standalone package behavior with any repo-local Code Mower tools",
            "command": "code-mower migration wrapper-rehearsal --repo-path . --json",
            "why": (
                "Gives existing product repos a shadow-mode migration check before "
                "they replace mirrored tool files with a pinned standalone package."
            ),
        },
        {
            "id": "package-install-rehearsal",
            "title": "Prove the package-installed path in a fresh toy repo",
            "command": (
                "code-mower migration package-install-rehearsal "
                f"--package-spec {package_spec} --allow-package-index --json"
            ),
            "why": (
                "Installs Code Mower into a clean venv, verifies the easy-mode "
                "starter path in a fresh toy repo, writes the first value-report "
                "and cloud dry-run artifacts, emits `first_user_readiness`, and "
                "optionally checks a real repo when --repo-path is provided. "
                "Wrapper-bearing repos get parity checks; fresh external repos "
                "get installed-CLI readiness checks. The default release path "
                "is an explicit package-index rehearsal of the current "
                "published PyPI package; GitHub tags remain a release-debug "
                "fallback."
            ),
            "artifacts": [
                "outputs/package-install-rehearsal.json",
                "outputs/first-user-readiness.json",
            ],
        },
        {
            "id": "calibration-auto-discover",
            "title": "Bootstrap a project-specific draft corpus from recent PRs",
            "command": (
                f"code-mower calibration auto-discover --repo {repo} --last-n 20 "
                "--output .code-mower/draft-calibration-corpus.json"
            ),
            "why": (
                "Uses recent merged PR metadata and structured audit trailers to "
                "create a reviewable starter corpus for your actual codebase. "
                "Confirm every disposition before using it for lane promotion."
            ),
        },
        {
            "id": "value-report",
            "title": "Generate the first reviewer value report",
            "command": (
                "code-mower calibration value-report .code-mower/draft-calibration-corpus.json "
                + (
                    "--runs .code-mower/calibration-results/calibration-run-results.json "
                    if calibration_lanes else ""
                )
                + "--spend .code-mower.generated/reviewer-spend.json "
                "--output reviewer-value-report.md"
            ),
            "why": "Converts reviewer outcomes into useful-rate, precision, latency, and spend evidence.",
        },
        {
            "id": "calibration-evidence",
            "title": "Write adjudicated calibration evidence for metrics",
            "command": (
                "code-mower calibration evidence .code-mower/draft-calibration-corpus.json "
                "--json > calibration-evidence.json"
            ),
            "why": "Creates the reviewer evidence input consumed by metrics and lane policy.",
        },
        {
            "id": "lane-policy",
            "title": "Decide informational, selective, and merge-gating lanes from evidence",
            "command": (
                "code-mower reviewer-metrics calibration-evidence.json "
                "--spend .code-mower.generated/reviewer-spend.json "
                "--json > reviewer-metrics.json && "
                "code-mower calibration policy reviewer-metrics.json --json > lane-policy.json"
            ),
            "why": "Keeps new reviewers informational until measured on the real codebase.",
            "informational_lanes": informational_lanes,
        },
        {
            "id": "context-packs",
            "title": "Add selective context packs for repeated review blind spots",
            "command": "code-mower context-packs .code-mower.generated/context-packs.json --json",
            "why": "Lets lanes request important surrounding files without bloating every audit.",
        },
        {
            "id": "cloud-export",
            "title": "Export a local benchmark bundle when ready to share aggregate data",
            "command": (
                "code-mower cloud export "
                "--report reviewer-metrics=reviewer-metrics.json "
                "--report lane-policy=lane-policy.json "
                "--report value-report=reviewer-value-report.md "
                "--output-dir .code-mower/cloud-benchmark-bundle --json"
            ),
            "why": "Produces a local, source-free bundle for future opt-in benchmarking/reporting.",
        },
        {
            "id": "cloud-setup",
            "title": "Store a team ingest token locally when opting into cloud sharing",
            "command": (
                "code-mower cloud setup --token-stdin "
                "--team-id YOUR_TEAM_SLUG "
                "--install-id YOUR_INSTALL_ID "
                "--out ~/.config/code-mower/tokens/YOUR_INSTALL_ID.env"
            ),
            "why": (
                "Writes a private 0600 token file and avoids echoing the full "
                "token in logs."
            ),
        },
        {
            "id": "cloud-upload-dry-run",
            "title": "Preview cloud sharing without sending data",
            "command": (
                "code-mower cloud upload .code-mower/cloud-benchmark-bundle "
                "--dry-run --json"
            ),
            "why": (
                "Shows the exact metadata-only upload shape before any network "
                "transfer."
            ),
        },
        {
            "id": "cloud-dogfood-dry-run",
            "title": "Preview the routine dogfood upload path",
            "command": (
                "source ~/.config/code-mower/tokens/YOUR_INSTALL_ID.env && "
                "code-mower cloud dogfood --json"
            ),
            "why": (
                "Uses the same token file and auto-detected repo metadata that "
                "a regular team upload will use, while still avoiding network "
                "transfer."
            ),
        },
        {
            "id": "cloud-dogfood-upload",
            "title": "Send routine dogfood metadata after the preview is clean",
            "command": (
                "source ~/.config/code-mower/tokens/YOUR_INSTALL_ID.env && "
                "code-mower cloud dogfood --yes --json"
            ),
            "why": (
                "Uploads sanitized metadata and a dogfood event so CodeMower.com "
                "can show repo, provider/lens, cost, latency, and recommendation "
                "rows over time."
            ),
        },
        {
            "id": "cloud-catch-up-dry-run",
            "title": "Preview recent GitHub Actions catch-up metadata",
            "command": (
                "source ~/.config/code-mower/tokens/YOUR_INSTALL_ID.env && "
                f"code-mower cloud catch-up --repo-slug {quoted_repo} --limit 50 --json"
            ),
            "why": (
                "Backfills recent workflow_run events from GitHub Actions while "
                "remaining dry-run by default. Branch names and commit SHAs stay "
                "excluded unless --include-git-ref is explicit."
            ),
        },
        {
            "id": "cloud-catch-up-upload",
            "title": "Upload catch-up metadata after reviewing the dry run",
            "command": (
                "source ~/.config/code-mower/tokens/YOUR_INSTALL_ID.env && "
                f"code-mower cloud catch-up --repo-slug {quoted_repo} --limit 50 --yes --json"
            ),
            "why": (
                "Helps a new dashboard become useful quickly by adding sanitized "
                "historical workflow metadata without uploading source, diffs, "
                "transcripts, branch names, or commit SHAs by default."
            ),
        },
    ]

    if calibration_lanes:
        value_report_index = next(i for i, step in enumerate(steps) if step["id"] == "value-report")
        steps.insert(value_report_index, {
            "id": "calibration-run",
            "title": "Run calibration for the selected executable lanes",
            "command": (
                "code-mower calibration run .code-mower/draft-calibration-corpus.json "
                f"--lanes {shlex.quote(','.join(calibration_lanes))} "
                "--results-dir .code-mower/calibration-results --json"
            ),
            "why": (
                "After confirming the draft corpus dispositions, run only executable "
                "calibration lanes in the selected profile. Keep raw results local."
            ),
            "lanes": calibration_lanes,
        })
    return steps


def render_next_steps_text(payload: Mapping[str, Any]) -> str:
    lines = [
        f"Code Mower next steps ({payload['profile']})",
        "",
        "Lanes: " + ", ".join(payload.get("lanes", [])),
        "",
    ]
    for index, step in enumerate(payload.get("steps", []), start=1):
        lines.append(f"{index}. {step['title']}")
        lines.append(f"   command: {step['command']}")
        lines.append(f"   why: {step['why']}")
        if step.get("guide"):
            lines.append(f"   guide: {step['guide']}")
    if not payload.get("advanced"):
        lines.extend([
            "",
            "Later: calibration, migration, and optional cloud guidance:",
            "  " + str(payload.get("advanced_command", "code-mower next-steps --advanced")),
        ])
    return "\n".join(lines) + "\n"


def _resolve_provider_templates(path_text: str | None) -> Path:
    if path_text is None:
        return code_mower_package.resolve_provider_templates_path(DEFAULT_PROVIDER_TEMPLATES)
    return Path(path_text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default=DEFAULT_PROFILE)
    parser.add_argument("--repo", default="owner/repo")
    parser.add_argument("--pr", default="123")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--provider-templates", default=None)
    source.add_argument("--config", help="use repository selections; defaults to code-mower.yml when present")
    parser.add_argument(
        "--advanced",
        action="store_true",
        help="Include calibration, migration, package rehearsal, and optional cloud guidance.",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        config_path = args.config
        if not config_path and not args.provider_templates and Path("code-mower.yml").is_file():
            config_path = "code-mower.yml"
        config: Mapping[str, Any] | None = None
        if config_path:
            config = load_config(Path(config_path))
            templates = {"profiles": config.get("profiles"), "provider_templates": config.get("lanes")}
        else:
            templates = code_mower_package.load_provider_templates(
                _resolve_provider_templates(args.provider_templates)
            )
        payload = build_next_steps(
            templates,
            profile=args.profile,
            repo=args.repo,
            pr=args.pr,
            advanced=args.advanced,
            config_path=config_path,
            config=config,
            provider_templates_path=args.provider_templates,
        )
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(render_next_steps_text(payload), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
