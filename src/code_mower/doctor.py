#!/usr/bin/env python3
"""Run provider-neutral Code Mower setup and runtime checks."""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

if __package__ in {None, ""}:
    module_dir = Path(__file__).resolve().parent
    sys.path.insert(0, str(module_dir.parent))
    if module_dir.name == "code_mower":  # pragma: no cover - extracted direct CLI.
        from code_mower import config as code_mower_config
        from code_mower import doctor_checks as _doctor_checks
        from code_mower import package as code_mower_package
    else:
        from tools import code_mower_config, code_mower_package, doctor_checks as _doctor_checks
elif __package__ == "tools":
    from tools import code_mower_config, code_mower_package, doctor_checks as _doctor_checks
else:  # pragma: no cover - exercised after package extraction.
    from . import config as code_mower_config
    from . import doctor_checks as _doctor_checks
    from . import package as code_mower_package


ACTIONS_COST_SAMPLE_DEFAULT = _doctor_checks.ACTIONS_COST_SAMPLE_DEFAULT
ACTIONS_COST_SAMPLE_MAX = _doctor_checks.ACTIONS_COST_SAMPLE_MAX
DEFAULT_CLOUD_TOKEN_DIR = _doctor_checks.DEFAULT_CLOUD_TOKEN_DIR
DEFAULT_CLOUD_TOKEN_ENV = _doctor_checks.DEFAULT_CLOUD_TOKEN_ENV
GITHUB_ACTIONS_APP_ID = _doctor_checks.GITHUB_ACTIONS_APP_ID
STATUS_FAIL = _doctor_checks.STATUS_FAIL
STATUS_PASS = _doctor_checks.STATUS_PASS
STATUS_SKIP = _doctor_checks.STATUS_SKIP
STATUS_WARN = _doctor_checks.STATUS_WARN
DoctorCheck = _doctor_checks.DoctorCheck
DoctorReport = _doctor_checks.DoctorReport
_auth_probe_output_detail = _doctor_checks.auth_probe_output_detail
_check_cloud_token_surface = _doctor_checks.check_cloud_token_surface
_evaluate_json_probe = _doctor_checks.evaluate_json_probe
_local_cli_probe_remediation = _doctor_checks.local_cli_probe_remediation
render_doctor_summary = _doctor_checks.render_doctor_summary
render_doctor_text = _doctor_checks.render_doctor_text
doctor_report_payload = _doctor_checks.doctor_report_payload
redact_local_path_text = _doctor_checks.redact_local_path_text
share_safe_doctor_report = _doctor_checks.share_safe_doctor_report
resolve_doctor_config_path = _doctor_checks.resolve_doctor_config_path
resolve_doctor_config_path_for_script = _doctor_checks.resolve_doctor_config_path_for_script
resolve_doctor_provider_templates_path = _doctor_checks.resolve_doctor_provider_templates_path
run_container_doctor = _doctor_checks.run_container_doctor
run_doctor = _doctor_checks.run_doctor
_token_file_mentions_cloud_token = _doctor_checks.token_file_mentions_cloud_token
_apply_first_run_defaults = _doctor_checks.apply_first_run_defaults
detect_repo_slug = _doctor_checks.detect_repo_slug
normalize_repo_slug = _doctor_checks.normalize_repo_slug
check_adoption_campaign_readiness = _doctor_checks.check_adoption_campaign_readiness
check_local_pr_budget = _doctor_checks.check_local_pr_budget
load_runner_environment = _doctor_checks.load_runner_environment


def board_startup_grace() -> Any:
    """The bounded Board startup grace this command opts into.

    `code-mower board serve` and a doctor snapshot are often run back to back,
    so this run re-observes a not-yet-visible Board for a short bounded budget
    (`CODE_MOWER_BOARD_STARTUP_GRACE_SECONDS`, `0` to disable). A visible Board
    is reported with no wait, so nothing about a stopped, wrong-repository,
    stale-version, or unhealthy Board is deferred.
    """

    from code_mower import lane_status

    return lane_status.StartupGrace()


class _OnboardingConfigPath(Path):
    """Supply the validator's required repository list without changing the checkout."""

    def __init__(self, path: Path, text: str) -> None:
        super().__init__(path)
        self._text = text + "\nrepositories: []\n"

    def read_text(self, *args: Any, **kwargs: Any) -> str:
        return self._text

    def with_segments(self, *segments: Any) -> Path:
        return Path(*segments)


def _source_repo_uses_starter_config(cwd: Path, config_path: Path) -> bool:
    """Return true when doctor is running from Code Mower's source tree."""

    try:
        config_path.resolve().relative_to(cwd.resolve())
    except ValueError:
        return False
    return (
        config_path.name == "code-mower.example.yml"
        and (cwd / "pyproject.toml").is_file()
        and (cwd / "src" / "code_mower" / "templates" / "code-mower.example.yml").is_file()
    )


def _doctor_config_source_label(
    *,
    config_arg: str,
    config_path: Path,
    easy: bool,
    cwd: Path | None = None,
    packaged_starter: bool = False,
) -> str:
    """Classify the config source for adoption-facing doctor output.

    ``--packaged-starter`` names the maintained package resource directly, so it
    classifies as the starter without consulting cwd-local files. ``--easy`` is
    only a first-run profile alias whose starter fallback depends on what the
    working directory happens to contain, so it stays a separate question.
    """

    cwd = cwd or Path.cwd()
    if packaged_starter:
        return "packaged_starter"
    if config_arg != "code-mower.yml":
        return "explicit_config"
    if config_path.name == "code-mower.example.yml" and easy:
        if _source_repo_uses_starter_config(cwd, config_path):
            return "source_tree_starter"
        return "packaged_starter"
    return "repository_config"


def _doctor_config_error_message(
    exc: Exception, *, config_arg: str, include_local_paths: bool = True
) -> str:
    requested = str(config_arg)
    lines = [
        f"error: {exc}",
        f"Doctor looked for config {requested!r} from cwd {Path.cwd()}.",
    ]
    if requested == "code-mower.yml":
        lines.append(
            "Run from a repository that has `.code-mower/policy.yml` (or legacy "
            "`code-mower.yml`), run `code-mower init --preset team --apply` to "
            "initialize one, or pass the config path explicitly."
        )
    else:
        lines.append(
            "Pass the path to the repository's `.code-mower/policy.yml` (or "
            "legacy `code-mower.yml`), or rerun from the repository checkout "
            "with `code-mower doctor --adoption --repo OWNER/REPO`."
        )
    message = "\n".join(lines)
    return message if include_local_paths else redact_local_path_text(message)


_DOCTOR_COMPAT_EXPORTS = (
    DEFAULT_CLOUD_TOKEN_DIR,
    DEFAULT_CLOUD_TOKEN_ENV,
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_SKIP,
    STATUS_WARN,
    DoctorCheck,
    DoctorReport,
    _auth_probe_output_detail,
    _check_cloud_token_surface,
    _evaluate_json_probe,
    _apply_first_run_defaults,
    _local_cli_probe_remediation,
    resolve_doctor_config_path_for_script,
    resolve_doctor_provider_templates_path,
    _token_file_mentions_cloud_token,
    _doctor_config_source_label,
)


def _container_doctor_main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="code-mower doctor --container",
        description="Run privacy-safe Linux container runtime diagnostics.",
    )
    parser.add_argument(
        "--container",
        action="store_true",
        help="Run Linux container runtime readiness checks.",
    )
    parser.add_argument(
        "--healthcheck",
        action="store_true",
        help="Lightweight readiness probe for Docker HEALTHCHECK (skips external network probe unless --online is set).",
    )
    parser.add_argument(
        "--profile",
        default=None,
        help="Provider profile to validate (metadata-only, codex, claude, both).",
    )
    parser.add_argument(
        "--posture",
        default=None,
        help="Operational write posture (demonstrator, shadow, active-supervised).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Durable volume path to validate (defaults to CODE_MOWER_DATA_DIR or /var/lib/code-mower).",
    )
    parser.add_argument(
        "--github-api-url",
        default=None,
        help="GitHub API HTTPS endpoint for reachability checks.",
    )
    net_group = parser.add_mutually_exclusive_group()
    net_group.add_argument(
        "--offline",
        action="store_true",
        help="Skip outbound GitHub API reachability probe.",
    )
    net_group.add_argument(
        "--online",
        action="store_true",
        help="Force outbound GitHub API reachability probe even with --healthcheck.",
    )
    parser.add_argument("--http-timeout", type=int, default=5)
    parser.add_argument(
        "--max-clock-skew",
        type=int,
        default=_doctor_checks.DEFAULT_MAX_CLOCK_SKEW_SECONDS,
        help="Maximum tolerated system clock skew in seconds before warning.",
    )
    detail_group = parser.add_mutually_exclusive_group()
    detail_group.add_argument("--concise", action="store_true")
    detail_group.add_argument("--advanced", action="store_true")
    path_group = parser.add_mutually_exclusive_group()
    path_group.add_argument("--share-safe", action="store_true")
    path_group.add_argument("--include-local-paths", action="store_true")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.http_timeout < 1:
        parser.error("--http-timeout must be at least 1")
    if args.max_clock_skew < 0:
        parser.error("--max-clock-skew must be non-negative")

    include_local_paths = bool(args.include_local_paths and not args.share_safe)
    offline_override: bool | None = (
        True if args.offline else (False if args.online else None)
    )
    report = run_container_doctor(
        data_dir=args.data_dir,
        profile=args.profile,
        posture=args.posture,
        api_url=args.github_api_url,
        offline=offline_override,
        healthcheck=bool(args.healthcheck and not args.online),
        http_timeout=args.http_timeout,
        max_clock_skew_seconds=args.max_clock_skew,
        include_local_paths=include_local_paths,
    )

    if args.json:
        print(
            json.dumps(
                doctor_report_payload(report, include_local_paths=include_local_paths),
                indent=2,
                sort_keys=True,
            )
        )
    elif args.healthcheck:
        status_label = "FAIL" if report.failures or (args.strict and report.warnings) else "OK"
        print(
            f"container healthcheck: {status_label} "
            f"(checks={len(report.checks)}, failures={report.failures}, warnings={report.warnings})"
        )
    elif args.concise and not args.advanced:
        print(render_doctor_summary(report), end="")
    else:
        print(render_doctor_text(report), end="")

    if report.failures:
        return 1
    if args.strict and report.warnings:
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    # Slack has a deliberately separate output boundary: generic doctor output
    # includes repository paths and provider details unsuitable for this surface.
    # Preserve the original argv once: later defaults must distinguish an
    # omitted flag from an explicit false-by-default argparse value.
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if "--slack" in raw_args:
        from code_mower import slack_setup

        raw_args.remove("--slack")
        return slack_setup.main(["doctor", *raw_args])
    if "--container" in raw_args:
        return _container_doctor_main(raw_args)
    if "--fleet" in raw_args:
        from code_mower import doctor_fleet

        return doctor_fleet.main(raw_args)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--slack", action="store_true", help="Run only the optional redacted Slack doctor; use --slack --help for probe options.")
    parser.add_argument("--container", action="store_true", help="Run privacy-safe Linux container runtime diagnostics; use --container --help for container options.")
    parser.add_argument("--fleet", action="store_true", help="Run a deterministic fleet consistency audit across repos, rules, runners, and Cloud Gate; use --fleet --help for options.")
    parser.add_argument('--context-online', action='store_true', help='Deliberately verify selected context authorization; never searches')
    parser.add_argument('--context-state-dir', type=Path, help='Private context store outside repositories')
    # Defaulted after parsing so that an explicit positional selection stays
    # distinguishable from the default even when it names the same file.
    parser.add_argument("config", nargs="?", default=None)
    parser.add_argument("--config", dest="config_flag", default=None, metavar="PATH")
    parser.add_argument(
        "--provider-templates",
        default=code_mower_package.DEFAULT_PROVIDER_TEMPLATES,
    )
    parser.add_argument("--profile", default=None)
    parser.add_argument("--easy", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--packaged-starter", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--v05", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--preflight", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--adoption",
        action="store_true",
        help=(
            "first-run adoption preset: run preflight checks against the "
            "explicit or inferred GitHub repository and surface setup gaps"
        ),
    )
    parser.add_argument("--campaign", action="store_true", help=argparse.SUPPRESS)
    pilot_group = parser.add_mutually_exclusive_group()
    pilot_group.add_argument("--supervised-pilot", action="store_true", help=argparse.SUPPRESS)
    pilot_group.add_argument("--manual-pilot", action="store_true", help=argparse.SUPPRESS)
    pilot_group.add_argument("--promoted-pilot", action="store_true", help=argparse.SUPPRESS)
    posture_group = parser.add_mutually_exclusive_group()
    posture_group.add_argument(
        "--adoption-posture",
        choices=("reviewer-gate", "hosted-builders", "orchestrator-only"),
        default="reviewer-gate",
        help=(
            "doctor posture for first-run adoption; reviewer-gate checks local "
            "Codex/Claude CLIs, while hosted-builders and orchestrator-only "
            "keep GitHub/cloud/setup checks visible but skip local CLI probes"
        ),
    )
    posture_group.add_argument(
        "--hosted-builders",
        action="store_const",
        const="hosted-builders",
        dest="adoption_posture",
        help=(
            "alias for --adoption-posture hosted-builders; use when this "
            "machine observes or dispatches hosted builder lanes instead of "
            "running local Codex/Claude CLIs"
        ),
    )
    posture_group.add_argument(
        "--orchestrator-only",
        action="store_const",
        const="orchestrator-only",
        dest="adoption_posture",
        help=(
            "alias for --adoption-posture orchestrator-only; use when this "
            "machine coordinates lanes but does not execute local reviewer CLIs"
        ),
    )
    parser.add_argument(
        "--repo",
        metavar="OWNER/REPO",
        help=(
            "GitHub repository to inspect. When omitted, --adoption and "
            "--fix-branch-protection can infer the target from remote.origin"
        ),
    )
    parser.add_argument(
        "--devin",
        action="store_true",
        help=(
            "report optional Devin readiness even when Devin is not selected: "
            "local CLI, hosted v3, and unavailable postures with their next actions"
        ),
    )
    parser.add_argument("--probe-runtime", action="store_true")
    parser.add_argument(
        "--github",
        action="store_true",
        help="inspect GitHub repo visibility, branch protection, and provider setup hints",
    )
    parser.add_argument(
        "--fix-branch-protection",
        action="store_true",
        help="bootstrap (Stage 1 PUT on 404) or update/rebind code-mower/gate (Stage 2 PATCH) branch protection with Any source (app_id: -1) or --gate-app-id",
    )
    parser.add_argument("--branch-protection-stage", choices=code_mower_config.ALLOWED_BRANCH_PROTECTION_STAGES, default=None, help="stage for --fix-branch-protection: auto (default), ci (Stage 1 PUT on 404), or gate (Stage 2 PATCH code-mower/gate)")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="preview --fix-branch-protection PUT/PATCH payload without mutating GitHub branch protection",
    )
    parser.add_argument(
        "--gate-app-id",
        type=int,
        default=None,
        help="expected GitHub App ID for code-mower/gate branch protection (or target app_id for --fix-branch-protection)",
    )
    parser.add_argument(
        "--cloud",
        action="store_true",
        help="check optional Code Mower Cloud token setup without reading or printing token values",
    )
    parser.add_argument(
        "--runner",
        action="store_true",
        help="check self-hosted macOS local audit runner readiness",
    )
    parser.add_argument(
        "--runner-env-file",
        type=Path,
        default=None,
        help=(
            "probe --runner with the exact private service .env file; the file "
            "must be a regular, non-symlink file with no group/other permissions"
        ),
    )
    parser.add_argument("--http-timeout", type=int, default=5)
    parser.add_argument(
        "--actions-cost-sample",
        type=int,
        default=ACTIONS_COST_SAMPLE_DEFAULT,
        help=(
            "number of recent Actions runs to sample for private-repo cost "
            f"diagnostics, capped at {ACTIONS_COST_SAMPLE_MAX}"
        ),
    )
    parser.add_argument(
        "--actionlint-bin",
        default="actionlint",
        help="actionlint executable used by --runner generated-workflow checks",
    )
    parser.add_argument(
        "--provider-credential-file",
        type=Path,
        default=None,
        help="explicit provider credential env file for campaign/adoption checks",
    )
    parser.add_argument(
        "--provider-profile",
        default="",
        help="stored provider profile selector in ~/.config/code-mower for campaign/adoption checks",
    )
    parser.add_argument(
        "--provider-config-dir",
        type=Path,
        default=None,
        help="directory with provider credential profiles (defaults to ~/.config/code-mower)",
    )
    parser.add_argument(
        "--operational-evidence", type=Path,
        help="Include closed local acceptance observations; never polls, retries or uploads",
    )
    parser.add_argument(
        "--pr-budget",
        action="store_true",
        help="evaluate local branch diff against advisory PR size thresholds",
    )
    parser.add_argument(
        "--base",
        default="origin/main",
        help="base git ref for --pr-budget (default: origin/main)",
    )
    parser.add_argument("--max-loc", type=int, default=None, help="advisory max changed LOC for --pr-budget")
    parser.add_argument("--max-files", type=int, default=None, help="advisory max changed files for --pr-budget")
    parser.add_argument("--max-diff-bytes", type=int, default=None, help="advisory max diff bytes for --pr-budget")
    detail_group = parser.add_mutually_exclusive_group()
    detail_group.add_argument(
        "--concise",
        action="store_true",
        help=(
            "render a posture-scoped summary: every check still runs, but text "
            "output leads with active failures and owner actions and counts the "
            "remaining warnings by group"
        ),
    )
    path_group = parser.add_mutually_exclusive_group()
    path_group.add_argument(
        "--share-safe",
        action="store_true",
        help=(
            "redact local config, checkout, executable, workflow, and template "
            "paths from text and JSON output"
        ),
    )
    path_group.add_argument(
        "--include-local-paths",
        action="store_true",
        help=(
            "include local diagnostic paths; adoption and hosted postures redact "
            "them by default"
        ),
    )
    detail_group.add_argument(
        "--advanced",
        action="store_true",
        help="render every check in the text output (the default detail level)",
    )
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if any(v is not None for v in (args.max_loc, args.max_files, args.max_diff_bytes)) and not args.pr_budget:
        parser.error("--max-loc, --max-files, and --max-diff-bytes require --pr-budget")
    if args.dry_run and not args.fix_branch_protection:
        parser.error("--dry-run requires --fix-branch-protection")
    if args.branch_protection_stage is not None and not args.fix_branch_protection: parser.error("--branch-protection-stage requires --fix-branch-protection")  # noqa: E701
    if args.gate_app_id is not None and (
        args.gate_app_id <= 0 or args.gate_app_id == GITHUB_ACTIONS_APP_ID
    ):
        parser.error(
            f"--gate-app-id must be a positive GitHub App ID other than {GITHUB_ACTIONS_APP_ID} (GitHub Actions)"
        )
    if args.fix_branch_protection or args.gate_app_id is not None:
        args.github = True
    normalized_repo = ""
    if args.repo is not None:
        try:
            normalized_repo = normalize_repo_slug(args.repo, option="--repo")
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    runner_environ = None
    if args.runner_env_file is not None:
        if not args.runner:
            parser.error("--runner-env-file requires --runner")
        try:
            runner_environ = load_runner_environment(args.runner_env_file)
        except (OSError, ValueError) as exc:
            parser.error(f"invalid --runner-env-file: {exc}")

    if args.supervised_pilot or args.manual_pilot or args.promoted_pilot:
        args.adoption = True
        args.preflight = True
    pilot_mode = "promoted" if args.promoted_pilot else "manual"
    if args.campaign:
        args.adoption = True
    if args.adoption:
        args.preflight = True
    include_local_paths = args.include_local_paths or not (
        args.share_safe
        or args.adoption
        or args.adoption_posture in {"hosted-builders", "orchestrator-only"}
    )
    cloud_explicit = "--cloud" in raw_args
    runtime_probe_explicit = "--probe-runtime" in raw_args
    provider_templates_explicit = any(
        arg == "--provider-templates" or arg.startswith("--provider-templates=")
        for arg in raw_args
    )
    if args.config is not None and args.config_flag is not None:
        parser.error("pass either a positional config or --config, not both")
    args.config = args.config if args.config is not None else args.config_flag
    explicit_config = args.config is not None
    _apply_first_run_defaults(args)
    policy_path = Path(args.config) if explicit_config else Path.cwd() / code_mower_config.POLICY_SPEC_REL_PATH
    try:
        has_policy_candidate = not args.packaged_starter and (
            policy_path.match(code_mower_config.POLICY_SPEC_REL_PATH) if explicit_config
            else policy_path.exists() or policy_path.is_symlink()
        )
        if has_policy_candidate and not explicit_config:
            policy_path = code_mower_config.resolve_repo_config_path(Path.cwd())
    except (code_mower_config.ConfigError, OSError, RuntimeError) as exc:  # Python 3.12 symlink loops
        message = f"error: {exc}"
        print(message if include_local_paths else redact_local_path_text(message), file=sys.stderr)
        return 1
    configless_starter_requested = args.packaged_starter or (
        not explicit_config and not has_policy_candidate and not Path("code-mower.yml").is_file()
    )
    if (
        args.adoption_posture == "orchestrator-only"
        and configless_starter_requested
    ):
        # The adoption preset predates observer postures and expands to local
        # runtime plus optional Cloud checks.  Those are useful on a reviewer
        # host, but an orchestrator only needs the repository-facing checks it
        # selected.  Preserve deliberate additions to the command line.
        if not cloud_explicit:
            args.cloud = False
        if not runtime_probe_explicit:
            args.probe_runtime = False
    if args.easy and args.profile is None:
        args.profile = "recommended"
    if args.config is None:
        args.config = "code-mower.yml"
    if args.packaged_starter and explicit_config:
        # Two contradictory explicit selections. Ignoring either one would check a
        # configuration the caller did not ask for, so neither is guessed at.
        print(
            "error: --packaged-starter selects the maintained packaged starter; "
            f"remove it or the explicit config {args.config!r}",
            file=sys.stderr,
        )
        return 1

    def run_selected_doctor() -> DoctorReport:
        if has_policy_candidate:
            parser.set_defaults(**dict.fromkeys(vars(args), object()))  # Distinguish omissions from explicit defaults.
            requested = vars(parser.parse_args(raw_args))
            allowed_v2 = {
                "config", "config_flag", "provider_templates", "profile", "easy", "operational_evidence",
                "pr_budget", "base", "max_loc", "max_files", "max_diff_bytes", "concise", "advanced",
                "share_safe", "include_local_paths", "strict", "json",
                "adoption", "adoption_posture", "repo", "devin", "github", "probe_runtime",
                "fix_branch_protection", "dry_run", "branch_protection_stage", "gate_app_id",
                "http_timeout", "actions_cost_sample",
            }
            unsupported_flags = [
                f'--{dest.replace("_", "-")}' for dest, val in requested.items()
                if dest not in allowed_v2 and val != parser.get_default(dest)
            ]
            v2_repo_root = policy_path.parent.parent if explicit_config else Path.cwd()
            v2_repo_slug = normalized_repo
            v2_repo_source = "explicit" if v2_repo_slug else ""
            return _doctor_checks.run_policy_v2_doctor(
                policy_path=policy_path,
                repo_root=v2_repo_root,
                provider_templates_path=resolve_doctor_provider_templates_path(args.provider_templates),
                profile=args.profile,
                unsupported_flags=unsupported_flags,
                repo_slug=v2_repo_slug,
                repo_source=v2_repo_source,
                adoption=args.adoption,
                adoption_posture=args.adoption_posture,
                devin=args.devin,
                probe_runtime=runtime_probe_explicit or (args.probe_runtime and args.adoption_posture == "reviewer-gate"),
                github=args.github,
                http_timeout=args.http_timeout,
                actions_cost_sample=args.actions_cost_sample,
                gate_app_id=args.gate_app_id,
                fix_branch_protection=args.fix_branch_protection,
                fix_branch_protection_dry_run=args.dry_run,
                branch_protection_stage=args.branch_protection_stage,
                shareable=not include_local_paths,
            )
        config_path = (
            code_mower_package.packaged_starter_config_path()
            if args.packaged_starter
            else resolve_doctor_config_path(args.config, easy=args.easy)
        )
        repo_slug = ""
        repo_source = ""
        if normalized_repo:
            repo_slug = normalized_repo
            repo_source = "explicit"
        elif args.adoption:
            repo_slug = detect_repo_slug(Path.cwd())
            repo_source = "git_remote" if repo_slug else ""
        if args.fix_branch_protection and not args.adoption and not args.packaged_starter:
            try:
                text = config_path.read_text(encoding="utf-8")
                config = code_mower_config.load_config_text(text)
            except (OSError, ValueError):
                pass  # Let the normal doctor input checks report the error.
            else:
                if "repositories" not in config:
                    config_path = _OnboardingConfigPath(config_path, text)
                repos = config.get("repositories", [])
                surface = config.get("owner_surface", {})
                # Retargeting an undeclared repo strips its policy. Let GitHub setup infer it instead.
                if (
                    not args.repo and isinstance(repos, list)
                    and not any(isinstance(r, Mapping) and str(r.get("slug") or "").strip() for r in repos)
                    and not {"branch_protection", "gate"}.intersection(config)
                    and isinstance(surface, Mapping) and not {"gate_app_id", "owner_login"}.intersection(surface)
                ):
                    repo_slug = detect_repo_slug(config_path.parent if explicit_config else Path.cwd())
                    if explicit_config and not repo_slug:
                        repo_slug = detect_repo_slug(Path.cwd())
                    repo_source = "git_remote" if repo_slug else ""
        provider_templates_path = (
            code_mower_package.resolve_provider_templates_path(args.provider_templates)
            if args.packaged_starter and not provider_templates_explicit
            else resolve_doctor_provider_templates_path(args.provider_templates)
        )
        config_source = _doctor_config_source_label(
            config_arg=args.config, config_path=config_path, easy=args.easy, packaged_starter=args.packaged_starter,
        )
        report = run_doctor(
            config_path=config_path,
            provider_templates_path=provider_templates_path,
            profile=args.profile,
            repo_slug=repo_slug,
            repo_source=repo_source,
            config_source=config_source,
            adoption=args.adoption,
            adoption_posture=args.adoption_posture,
            campaign=args.campaign,
            devin=args.devin,
            supervised_pilot=bool(
                args.supervised_pilot or args.manual_pilot or args.promoted_pilot
            ),
            pilot_mode=pilot_mode,
            probe_runtime=args.probe_runtime,
            github=args.github,
            cloud=args.cloud,
            runner=args.runner,
            http_timeout=args.http_timeout,
            actions_cost_sample=args.actions_cost_sample,
            actionlint_bin=args.actionlint_bin,
            provider_credential_file=args.provider_credential_file,
            provider_profile=args.provider_profile,
            provider_config_dir=args.provider_config_dir,
            # A doctor snapshot is read by a person who may have just started a
            # Board, so this run opts into the bounded startup grace. Library
            # callers keep the single observation.
            board_startup_grace=board_startup_grace(),
            runner_environ=runner_environ,
            gate_app_id=args.gate_app_id,
            fix_branch_protection=args.fix_branch_protection,
            fix_branch_protection_dry_run=args.dry_run,
            branch_protection_stage=args.branch_protection_stage,
            **({'context_online': True} if args.context_online else {}),
            **({'context_state_dir': args.context_state_dir} if args.context_state_dir is not None else {}),
        )
        if args.devin and config_source in {"packaged_starter", "source_tree_starter"}:
            starter_devin_rem = {
                "provider.devin.selection": "Devin is not enabled in the packaged starter configuration; add a Devin lane to a saved repository config and rerun `code-mower doctor <config> --profile <profile> --devin`.",
                "provider.devin.postures": "Choose one Devin posture (local `devin-cli` via `devin auth login`, or hosted `devin-api-v3` via `DEVIN_API_KEY`, `DEVIN_ORG_ID`, and `CODE_MOWER_DEVIN_REPOSITORIES`) in a saved repository config, then rerun `code-mower doctor <config> --profile <profile> --devin`.",
            }
            report = replace(report, checks=tuple(
                replace(c, remediation=starter_devin_rem[c.name]) if c.status == STATUS_SKIP and c.name in starter_devin_rem else c
                for c in report.checks
            ))
        return report

    try:
        report = run_selected_doctor()
    except (code_mower_config.ConfigError, ValueError) as exc:
        print(
            _doctor_config_error_message(
                exc,
                config_arg=args.config,
                include_local_paths=include_local_paths,
            ),
            file=sys.stderr,
        )
        return 1

    if args.operational_evidence is not None:
        from code_mower import operational_evidence
        try:
            evidence = operational_evidence.acceptance_report(
                operational_evidence.read_record(args.operational_evidence)
            )
            evidence_checks = tuple(
                DoctorCheck(
                    name="operational." + item["id"], status=item["status"],
                    message=item["message"],
                    detail={key: item[key] for key in ("reason", "source", "observed_at", "coverage")},
                )
                for item in evidence["checks"]
            )
        except operational_evidence.EvidenceError:
            evidence_checks = (DoctorCheck(
                name="operational.input", status=STATUS_FAIL,
                message="operational_evidence_invalid",
            ),)
        report = replace(report, checks=report.checks + evidence_checks)

    if args.pr_budget:
        from code_mower import pr_budget as code_mower_pr_budget

        try:
            thresholds = code_mower_pr_budget.PrBudgetThresholds(
                max_loc=code_mower_pr_budget.DEFAULT_MAX_LOC if args.max_loc is None else args.max_loc,
                max_files=code_mower_pr_budget.DEFAULT_MAX_FILES if args.max_files is None else args.max_files,
                max_diff_bytes=code_mower_pr_budget.DEFAULT_MAX_DIFF_BYTES if args.max_diff_bytes is None else args.max_diff_bytes,
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        budget_check = check_local_pr_budget(repo_root=Path.cwd(), base_ref=args.base, thresholds=thresholds)
        report = replace(report, checks=report.checks + (budget_check,))

    # JSON keeps the complete report, and the explicit advanced and campaign
    # modes keep the full text view: a concise run only changes what a default
    # text run reads first.
    concise = args.concise and not args.advanced and not args.campaign
    output_report = (
        report if include_local_paths else share_safe_doctor_report(report)
    )
    if args.json:
        print(
            json.dumps(
                doctor_report_payload(report, include_local_paths=include_local_paths),
                indent=2,
                sort_keys=True,
            )
        )
    elif concise:
        print(render_doctor_summary(output_report), end="")
    else:
        print(render_doctor_text(output_report), end="")
    if report.failures:
        return 1
    if args.strict and report.warnings:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
