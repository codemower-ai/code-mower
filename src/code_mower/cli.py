#!/usr/bin/env python3
"""Command dispatcher for the packaged Code Mower CLI."""
# ruff: noqa: E402

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from types import ModuleType


def _source_checkout_install_spec() -> str:
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    try:
        text = pyproject.read_text(encoding="utf-8")
    except OSError:
        return "code-mower"
    match = re.search(r"^version\s*=\s*[\"']([^\"']+)[\"']", text, re.MULTILINE)
    version = match.group(1) if match else ""
    return f"code-mower=={version}" if version else "code-mower"


if __package__ in {None, ""}:
    raise SystemExit(
        "code_mower.cli is a packaged entrypoint. Install Code Mower with "
        f"`pipx install {_source_checkout_install_spec()}`. For source checkouts, create "
        "the supported development venv with `scripts/dev-python -m venv "
        ".venv && .venv/bin/python -m pip install -e .`, then run "
        "`.venv/bin/code-mower`."
    )

from . import __version__
from . import agent_setup as code_mower_agent_setup
from . import antigravity_cli_audit_pr
from . import antigravity_sdk_probe
from . import app_create as code_mower_app_create
from . import audit_findings as code_mower_audit_findings
from . import blind_review_coordinator
from . import board as code_mower_board
from . import bootstrap as code_mower_bootstrap
from . import builder_runs as code_mower_builder_runs
from . import checks as code_mower_checks
from . import claude_audit_pr
from . import claude_cli_bounce
from . import clear_stale
from . import companion as code_mower_companion
from . import coderabbit_cli_audit_pr
from . import devin_cli_audit_pr
from . import codex_audit_env_preflight
from . import codex_audit_pr
from . import codex_audit_schema_smoke
from . import controller as code_mower_controller
from . import code_mower_merge
from . import config as code_mower_config
from . import decisions as code_mower_decisions
from . import doctor as code_mower_doctor
from . import doctor_fleet as code_mower_doctor_fleet
from . import gemini_cli_audit_pr
from . import gate_health as code_mower_gate_health
from .github_app import cli as code_mower_github_app
from . import grok_build_audit_pr
from . import hermes_cli_audit_pr
from . import init as code_mower_init
from . import integration_plugins as code_mower_integration_plugins
from . import lane_delivery as code_mower_lane_delivery
from . import lane_status as code_mower_lane_status
from . import local_llm_audit_pr
from . import local_llm_bakeoff
from . import local_llm_calibration
from . import local_llm_profiles
from . import mcp_server as code_mower_mcp_server
from . import migration as code_mower_migration
from . import muse_cli_audit_pr
from . import next_steps as code_mower_next_steps
from . import package as code_mower_package
from . import policy_profiles as code_mower_policy_profiles
from . import policy_sync as code_mower_policy_sync
from . import preflight as code_mower_preflight
from . import prompts as code_mower_prompts
from . import replay as code_mower_replay
from . import runners as code_mower_runners
from . import self_update as code_mower_self_update
from . import session as code_mower_session
from . import smoke as code_mower_smoke
from . import stats as code_mower_stats
from . import saas_reviewer_labeler
from . import trailer_comment_labeler
from . import upgrade as code_mower_upgrade
from . import work_orders as code_mower_work_orders
from . import worker_service as code_mower_worker_service
from .provider_registry import REFERENCE_PROVIDERS
from .providers import build_provider_model_env_report


def _has_positional_config(argv: list[str], options_with_values: set[str]) -> bool:
    skip_next = False
    for arg in argv:
        if skip_next:
            skip_next = False
            continue
        if arg in options_with_values:
            skip_next = True
            continue
        if any(arg.startswith(f"{option}=") for option in options_with_values):
            continue
        if arg.startswith("-"):
            continue
        return True
    return False


def _default_config_args(
    argv: list[str],
    default_config: str = "code-mower.yml",
    options_with_values: set[str] | None = None,
) -> list[str]:
    if _has_positional_config(argv, options_with_values or set()):
        return argv
    return [default_config, *argv]


def _has_flag(argv: list[str], flag: str) -> bool:
    return any(arg == flag for arg in argv)


def _has_option(argv: list[str], option: str) -> bool:
    return any(arg.split("=", 1)[0] == option for arg in argv)


def _resolve_provider_templates_path(path_text: str) -> Path:
    return code_mower_package.resolve_provider_templates_path(path_text)


def _config_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="code-mower config")
    subparsers = parser.add_subparsers(dest="command", required=True)
    validate = subparsers.add_parser("validate")
    validate.add_argument("config", nargs="?", default="code-mower.yml")
    plan = subparsers.add_parser("plan")
    plan.add_argument("config", nargs="?", default="code-mower.yml")
    plan.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "validate":
        return code_mower_config.main([args.config, "--validate-only"])
    if args.command == "plan":
        forwarded = [args.config]
        if args.json:
            forwarded.append("--json")
        return code_mower_config.main(forwarded)
    raise AssertionError(f"unhandled config command: {args.command}")


def _providers_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="code-mower providers")
    parser.add_argument(
        "--provider-templates",
        default=None,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("list")
    sdk_probe = subparsers.add_parser("antigravity-sdk-probe")
    sdk_probe.add_argument(
        "--import-api",
        action="store_true",
        help="Import google.antigravity and report expected public API names.",
    )
    sdk_probe.add_argument("--json", action="store_true")
    show = subparsers.add_parser("show")
    show.add_argument("provider")
    show.add_argument("--json", action="store_true")
    provenance_env = subparsers.add_parser("provenance-env")
    provenance_env.add_argument(
        "--provider",
        action="append",
        default=[],
        help="Limit to a lane id or provider name. May be passed more than once.",
    )
    provenance_env.add_argument("--json", action="store_true")
    provenance_env.add_argument(
        "--shell",
        action="store_true",
        help="Print export command templates for missing model provenance.",
    )
    args = parser.parse_args(argv)

    try:
        provider_templates_path = (
            _resolve_provider_templates_path(code_mower_package.DEFAULT_PROVIDER_TEMPLATES)
            if args.provider_templates is None
            else Path(args.provider_templates)
        )
        templates = code_mower_package.load_provider_templates(
            provider_templates_path
        )
    except code_mower_config.ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    providers = templates["provider_templates"]

    if args.command == "list":
        for provider in sorted(providers):
            print(provider)
        return 0

    if args.command == "provenance-env":
        report = build_provider_model_env_report(
            REFERENCE_PROVIDERS,
            providers=tuple(args.provider),
        )
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        elif args.shell:
            for row in report["providers"]:
                if row["action"] == "set_model_env":
                    print(f"# {row['lane_id']} ({row['provider']})")
                    print(row["export_command"])
            if not any(row["action"] == "set_model_env" for row in report["providers"]):
                print("# No missing model-provenance env vars found.")
        else:
            print("Code Mower provider model provenance env setup")
            print(f"Status: {report['status']}")
            print(f"Providers: {report['provider_count']}")
            print(f"Missing model env: {report['missing_model_env_count']}")
            print(f"Missing CLI version probes: {report['missing_version_probe_count']}")
            for row in report["providers"]:
                if row["action"] == "set_model_env":
                    aliases = ", ".join(row["env_names"]) or "none"
                    print(
                        f"- {row['lane_id']}: set {row['preferred_env']} "
                        f"(aliases: {aliases})"
                    )
                elif row["driver"] == "local_cli" and row["version_source"] == "missing":
                    print(f"- {row['lane_id']}: CLI version probe is missing")
                elif row["model_source"] == "vendor_hidden":
                    print(f"- {row['lane_id']}: provider hides model/version metadata")
                elif row["model_source"] == "default":
                    print(f"- {row['lane_id']}: using configured default model")
                elif row["model_source"].startswith("profile:"):
                    print(f"- {row['lane_id']}: using profile model")
                elif row["model_source"] == "env":
                    print(f"- {row['lane_id']}: model env is configured")
                elif row["model_source"] == "not_applicable":
                    print(f"- {row['lane_id']}: model env is not applicable")
                else:
                    print(f"- {row['lane_id']}: model provenance is unknown")
        if report["unknown_providers"]:
            print(
                "error: unknown provider(s): "
                + ", ".join(report["unknown_providers"]),
                file=sys.stderr,
            )
            return 1
        return 0

    if args.command == "antigravity-sdk-probe":
        report = antigravity_sdk_probe.probe_antigravity_sdk(
            import_api=args.import_api,
        )
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print("Code Mower Antigravity SDK probe")
            print(f"Status: {report['status']}")
            print(f"Package: {report['package']}")
            print(f"Installed: {report['installed']}")
            if report["package_version"]:
                print(f"Version: {report['package_version']}")
            print(f"Importable: {report['importable']}")
            print(f"Message: {report['message']}")
        return 0

    if args.command == "show":
        provider = providers.get(args.provider)
        if not isinstance(provider, dict):
            print(f"error: unknown provider: {args.provider}", file=sys.stderr)
            return 1
        token_env = provider.get("token_env", [])
        review_hygiene = provider.get("review_hygiene", {})
        if not token_env and isinstance(review_hygiene, dict) and review_hygiene.get("token_env"):
            token_env = [review_hygiene["token_env"]]
        data = {
            "lane_id": provider.get("lane_id", args.provider),
            "type": provider.get("type", ""),
            "driver": provider.get("driver", ""),
            "provider": provider.get("provider", ""),
            "adapter": provider.get("adapter"),
            "events": list(provider.get("events", [])),
            "token_env": list(token_env),
            "token_env_any": list(provider.get("token_env_any", [])),
            "informational": bool(provider.get("informational", False)),
            "merge_authority": bool(provider.get("merge_authority", False)),
            "enabled_by_default": provider.get("enabled_by_default", True),
            "trigger_policy": provider.get("trigger_policy", "label"),
            "spend_policy": provider.get("spend_policy", "none"),
            "provider_config": provider.get("provider_config", {}),
        }
        if args.json:
            print(json.dumps(data, indent=2, sort_keys=True))
        else:
            print(f"{data['lane_id']}: {data['driver']} / {data['provider']}")
            print(f"spend_policy: {data['spend_policy']}")
        return 0

    raise AssertionError(f"unhandled providers command: {args.command}")


def _fetch_local_llm_models(api_base: str, api_key: str, timeout: int = 10) -> list[str]:
    request = urllib.request.Request(
        f"{api_base.rstrip('/')}/models",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    data = payload.get("data", []) if isinstance(payload, dict) else []
    return [
        str(entry.get("id"))
        for entry in data
        if isinstance(entry, dict) and entry.get("id")
    ]


def _local_llm_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="code-mower local-llm")
    subparsers = parser.add_subparsers(dest="command", required=True)
    profiles = subparsers.add_parser("profiles")
    profiles.add_argument("--json", action="store_true")
    probe = subparsers.add_parser("probe")
    probe.add_argument(
        "--profile",
        choices=local_llm_profiles.profile_ids(),
        default=None,
    )
    probe.add_argument(
        "--api-base",
        default=None,
    )
    probe.add_argument(
        "--api-key",
        default=None,
    )
    probe.add_argument(
        "--http-timeout",
        type=int,
        default=None,
    )
    probe.add_argument("--json", action="store_true")
    subparsers.add_parser("audit", add_help=False)
    subparsers.add_parser("bakeoff", add_help=False)
    subparsers.add_parser("calibrate", add_help=False)
    args, rest = parser.parse_known_args(argv)

    if args.command == "audit":
        return local_llm_audit_pr.main(rest)
    if args.command == "bakeoff":
        return local_llm_bakeoff.main(rest)
    if args.command == "calibrate":
        return local_llm_calibration.main(rest)
    if args.command == "profiles":
        data = [profile.as_dict() for profile in local_llm_profiles.list_profiles()]
        if args.json:
            print(json.dumps({"profiles": data}, indent=2, sort_keys=True))
        else:
            for profile in data:
                print(f"{profile['profile_id']}: {profile['model']} @ {profile['api_base']}")
        return 0
    if args.command == "probe":
        try:
            probe_timeout = (
                args.http_timeout
                if args.http_timeout is not None
                else int(
                    os.environ.get(
                        "LOCAL_LLM_PROBE_HTTP_TIMEOUT",
                        os.environ.get("LOCAL_LLM_HTTP_TIMEOUT", 10),
                    )
                )
            )
        except ValueError as exc:
            print(
                f"error: local LLM probe timeout must be an integer: {exc}",
                file=sys.stderr,
            )
            return 1
        try:
            profile_id = args.profile or os.environ.get("LOCAL_LLM_PROFILE") or ""
            profile = (
                local_llm_profiles.get_profile(profile_id)
                if profile_id
                else None
            )
        except KeyError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        api_base = (
            args.api_base
            or os.environ.get("LOCAL_LLM_API_BASE")
            or (profile.api_base if profile else local_llm_audit_pr.DEFAULT_API_BASE)
        )
        api_key = (
            args.api_key
            or os.environ.get("LOCAL_LLM_API_KEY")
            or (profile.api_key if profile else local_llm_audit_pr.DEFAULT_API_KEY)
        )
        resolved_profile_id = profile.profile_id if profile else profile_id
        try:
            models = _fetch_local_llm_models(
                api_base,
                api_key,
                probe_timeout,
            )
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
            print(f"error: local LLM probe failed: {exc}", file=sys.stderr)
            return 1
        payload = {
            "api_base": api_base,
            "profile_id": resolved_profile_id,
            "models": models,
        }
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            if resolved_profile_id:
                print(f"profile: {resolved_profile_id}")
            print(f"api_base: {api_base}")
            if models:
                for model in models:
                    print(model)
            else:
                print("no models reported")
        return 0
    raise AssertionError(f"unhandled local-llm command: {args.command}")


CommandHandler = Callable[[list[str]], int]


COMMAND_DESCRIPTIONS: dict[str, str] = {
    "agent": "Configure default AI builder identity and sync global builder rules.",
    "session": "Prepare session briefs and manage private remote work.",
    "slack": "Prepare optional private Slack setup and inspect redacted readiness.",
    "antigravity-cli": "Run an Antigravity/Gemini CLI structured audit lane.",
    "app": "Create and configure a GitHub App for Code Mower Cloud Gate.",
    "audit-findings": "Inspect sanitized audit verdicts and blocking findings for a PR head SHA.",
    "blind-review": "Coordinate hidden/blind review artifacts.",
    "board": "Serve, record, or manage a persistent local lane visibility board.",
    "bootstrap": "Bootstrap generated support files and workflow fixtures.",
    "builder": "Record source-free builder run provenance.",
    "builder-experiment": "Capture builder-side experiment metadata.",
    "calibration": "Create corpora, dispositions, policy, and value reports.",
    "claude-audit": "Run a Claude structured audit lane.",
    "claude-bounce": "Diagnose and retry Claude CLI auth with a clean subprocess env.",
    "clear-stale": "Clear stale terminal audit labels after a PR head changes.",
    "checks": "Detect and run a repository's native lint/test/build surface.",
    "cloud": "Export or upload sanitized benchmark metadata.",
    "companion": "Scaffold or drift-check companion bot instructions (Devin Bot, Grok Bot).",
    "config": "Validate or inspect a Code Mower config.",
    "context": "Record local external planning context manifests.",
    "context-graph": "Build, refresh, inspect, or remove a local repository graph.",
    "context-packs": "Build selective surrounding-file context packs.",
    "controller": "Compute supervised-pilot dispatch and merge-policy decisions.",
    "coderabbit-cli": "Run a CodeRabbit CLI informational lane.",
    "codex-audit": "Run a Codex structured audit lane.",
    "codex-audit-env-preflight": "Probe Codex audit environment setup.",
    "codex-audit-schema-smoke": "Smoke-test Codex audit schema parsing.",
    "decide": "Render or post a machine-readable audit decision marker.",
    "devin-cli-audit": "Run a Devin CLI structured audit lane.",
    "doctor": "Check runtime, GitHub access, reviewer setup, and privacy settings.",
    "fleet": "Audit fleet consistency, initialize fleet config, and upgrade thin-caller pins.",
    "gemini-cli": "Run a Gemini CLI structured audit lane.",
    "gate": "Explain a PR's current gate verdict or record an audit decision.",
    "gate-health": "Alert when audit gate infrastructure stalls.",
    "github-app": "Run DB-free GitHub App polling/webhook reconciliation and profile checks.",
    "grok-build": "Run a Grok Build informational audit lane.",
    "hermes-cli": "Run a Hermes CLI structured audit lane.",
    "init": "Initialize .code-mower/policy.yml (v2 default; --legacy-v1 for v1 workflows).",
    "lane-delivery": "Validate local builder lane delivery, handoff, and cleanup.",
    "lanes": "Show active PR lanes, gate state, local boards, and next action.",
    "local-llm": "Probe and run local OpenAI-compatible model lanes.",
    "mcp": "Run the read-only MCP server or look up sanitized local audit verdicts.",
    "migration": "Rehearse standalone package and wrapper migration paths.",
    "merge-plan": "Inspect merge-readiness signals and lane labels.",
    "muse-cli": "Run a Muse CLI structured audit lane.",
    "next-steps": "Print the recommended next actions after setup.",
    "package": "Build or inspect package extraction artifacts.",
    "plan": "Create local issue-derived planning artifacts.",
    "policy": "Inspect the effective 6 control knobs from code-mower.yml.",
    "preflight": "Run local cross-vendor pre-flight audit (non-merge-authority).",
    "project-context": "Create editable local project-context doctrine docs.",
    "prompts": "Inspect prompt/lens customization artifacts.",
    "productivity": "Report local throughput, reviewer quality, spend, and merge outcomes.",
    "providers": "List or inspect provider template definitions.",
    "release": "Run release qualification with adoption-result output.",
    "replay": "Run read-only local retroactive PR replay on recent commits.",
    "reviewer-metrics": "Compute reviewer metrics and value reports.",
    "runners": "Inspect, upgrade, and onboard self-hosted audit runners.",
    "saas-reviewer-labeler": "Apply labels from hosted reviewer comments.",
    "self-update": "Check for or install updates to the packaged code-mower CLI.",
    "smoke": "Verify end-to-end red -> fixed -> green seeded-defect gate enforcement.",
    "stats": "Report privacy-safe repository ROI telemetry (latency, round-1 pass, P0/P1 caught, 14d reverts).",
    "telemetry": "Inspect benchmark telemetry/event helpers.",
    "trailer-comment-labeler": "Apply labels from structured audit trailers.",
    "tracker": "Plan or apply guarded, idempotent Jira Cloud work-tracker mutations.",
    "upgrade": "Upgrade managed workflows in place while preserving repository settings.",
    "work-order": "Draft implementation work orders and builder experiment seeds.",
    "worker": "Initialize, pair, run, smoke-test, update, and manage the audit worker daemon.",
}


CORE_COMMANDS: tuple[str, ...] = (
    "init",
    "doctor",
    "policy",
    "preflight",
    "upgrade",
    "gate",
    "replay",
    "runners",
    "board",
    "mcp",
    "smoke",
)
FIRST_USER_COMMANDS = CORE_COMMANDS

OPTIONAL_INTEGRATION_COMMANDS = code_mower_integration_plugins.OPTIONAL_INTEGRATION_COMMANDS
_LEGACY_INTEGRATION_ALIASES = {
    "code_mower_slack": "slack",
    "code_mower_jira_mutations": "tracker",
    "context_graph_command": "context-graph",
    "code_mower_context_packs": "context-packs",
    "code_mower_cloud": "cloud",
    "code_mower_calibration": "calibration",
    "code_mower_release_qualify": "release",
    "code_mower_builder_experiment": "builder-experiment",
    "code_mower_telemetry": "telemetry",
    "code_mower_productivity_report": "productivity",
    "reviewer_metrics": "reviewer-metrics",
}


def __getattr__(name: str) -> ModuleType:
    command = _LEGACY_INTEGRATION_ALIASES.get(name)
    if command is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    plugin = code_mower_integration_plugins.resolve_plugin_for_command(command)
    if plugin is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return importlib.import_module(plugin.target_for_command(command)[0])


def _make_optional_integration_handler(cmd: str) -> CommandHandler:
    def dispatch(argv: list[str]) -> int:
        try:
            handler = code_mower_integration_plugins.load_integration_handler(cmd)
        except code_mower_integration_plugins.IntegrationPluginUnavailableError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        return handler(argv)

    return dispatch


def _init_main(argv: list[str]) -> int:
    if argv[:1] == ["project-context"]:
        return code_mower_work_orders.project_context_main(["init", *argv[1:]])
    options_with_values = {
        "--preset", "--profile", "--output-dir", "--with", "--builders", "--repo", "--add-repo",
        "--actionlint-bin", "--reusable-gate-ref", "--set-transport", "--tracker",
        "--context-connection", "--cloud-package-spec",
    }
    if (
        argv[:1] == ["auth"]
        or _has_flag(argv, "-h")
        or _has_flag(argv, "--help")
        or _has_flag(argv, "--easy")
        or _has_flag(argv, "--packaged-starter")
        or _has_flag(argv, "--v2")
        or _has_flag(argv, "--zero-workflow")
        or _has_flag(argv, "--thin")
        or _has_option(argv, "--preset")
        or _has_positional_config(argv, options_with_values)
    ):
        return code_mower_init.main(argv)
    # In a fresh checkout without code-mower.yml, pass argv directly so bare
    # `code-mower init` defaults to v2 `.code-mower/policy.yml` and legacy v1
    # flags render from the packaged starter instead of failing on a missing
    # file. A tracked root code-mower.yml always wins unless v2 is requested.
    if not code_mower_init.root_adoption_config_present():
        return code_mower_init.main(argv)
    return code_mower_init.main(
        _default_config_args(
            argv,
            default_config="code-mower.yml",
            options_with_values=options_with_values,
        )
    )


def _package_main(argv: list[str]) -> int:
    return code_mower_package.main(argv)


def _policy_main(argv: list[str]) -> int:
    if argv[:1] == ["sync-cloud"]:
        return code_mower_policy_sync.main(argv[1:])
    if argv[:1] in (["show"], ["validate"], ["preview-translate"]):
        return code_mower_policy_profiles.main_policy(argv)
    parser = argparse.ArgumentParser(prog="code-mower policy", description="Inspect, validate, and sync Code Mower policy.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("show", help="Show the 6 effective control knobs.")
    sub.add_parser("validate", help="Validate .code-mower/policy.yml or code-mower.yml fail-closed.")
    sub.add_parser("preview-translate", help="Preview translating CODEOWNERS and .claude/approvals.yml into .code-mower/policy.yml.")
    sub.add_parser("sync-cloud", help="Validate/export repo policy projection for Cloud Gate (POST /policy-sync is retired; use .code-mower/policy.yml auto-read).")
    args = parser.parse_args(argv)
    raise AssertionError(f"unhandled policy command: {args.command}")


def _gate_main(argv: list[str]) -> int:
    if argv[:1] == ["decide"]:
        return code_mower_decisions.main(argv[1:])
    if argv[:1] == ["explain"]:
        return code_mower_policy_profiles.main_gate(argv)

    parser = argparse.ArgumentParser(
        prog="code-mower gate",
        description="Inspect PR gate verdict receipts and record audit decisions.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("explain", help="Explain a PR's current gate verdict.")
    subparsers.add_parser("decide", help="Record an audit decision.")
    args = parser.parse_args(argv)
    raise AssertionError(f"unhandled gate command: {args.command}")


def _advanced_commands() -> tuple[str, ...]:
    return tuple(command for command in COMMAND_HANDLERS if command not in CORE_COMMANDS)


def _legacy_internal_commands() -> tuple[str, ...]:
    return tuple(
        command for command in _advanced_commands() if command not in OPTIONAL_INTEGRATION_COMMANDS
    )


def _format_command_rows(commands: tuple[str, ...]) -> list[str]:
    if not commands:
        return []
    width = max(len(command) for command in commands)
    return [
        f"  {command:<{width}}  {COMMAND_DESCRIPTIONS.get(command, '')}"
        for command in commands
    ]


def build_help_text(show_all: bool = False) -> str:
    lines = [
        "usage: code-mower [--version] <command> [args]",
        "",
        "Code Mower runs local-first AI peer review for pull requests.",
        "",
        "Core commands:",
        *_format_command_rows(CORE_COMMANDS),
    ]
    if show_all:
        lines.extend(
            [
                "",
                "Optional integrations (plugin-ready):",
                *_format_command_rows(OPTIONAL_INTEGRATION_COMMANDS),
                "",
                "Legacy / internal workflow commands:",
                *_format_command_rows(_legacy_internal_commands()),
            ]
        )
    lines.extend(
        [
            "",
            "Common first run:",
            "  code-mower replay --last 5  # optional; sends local commit diffs to configured reviewer CLIs",
            "  code-mower init --apply",
            "  code-mower smoke",
            "  code-mower doctor --adoption --repo OWNER/REPO",
            "  code-mower policy show",
            "  code-mower preflight --builder BUILDER",
            "  code-mower gate explain --pr NUMBER --repo OWNER/REPO",
            "  code-mower upgrade --dry-run",
        ]
    )
    if not show_all:
        lines.extend(
            [
                "",
                "Run code-mower --help-all for optional integrations and legacy/internal workflow commands.",
            ]
        )
    return "\n".join(lines) + "\n"


def _top_level_help(show_all: bool) -> str:
    return build_help_text(show_all)


COMMAND_HANDLERS: dict[str, CommandHandler] = {
    "agent": code_mower_agent_setup.main,
    "antigravity-cli": antigravity_cli_audit_pr.main,
    "app": code_mower_app_create.main,
    "audit-findings": code_mower_audit_findings.main,
    "blind-review": blind_review_coordinator.main,
    "board": code_mower_board.main,
    "bootstrap": code_mower_bootstrap.main,
    "builder": code_mower_builder_runs.main,
    "builder-experiment": _make_optional_integration_handler("builder-experiment"),
    "calibration": _make_optional_integration_handler("calibration"),
    "claude-audit": claude_audit_pr.main,
    "claude-bounce": claude_cli_bounce.main,
    "clear-stale": clear_stale.main,
    "checks": code_mower_checks.main,
    "cloud": _make_optional_integration_handler("cloud"),
    "companion": code_mower_companion.main,
    "config": _config_main,
    "context": code_mower_work_orders.context_main,
    "context-graph": _make_optional_integration_handler("context-graph"),
    "context-packs": _make_optional_integration_handler("context-packs"),
    "controller": code_mower_controller.main,
    "coderabbit-cli": coderabbit_cli_audit_pr.main,
    "codex-audit": codex_audit_pr.main,
    "codex-audit-env-preflight": codex_audit_env_preflight.main,
    "codex-audit-schema-smoke": codex_audit_schema_smoke.main,
    "decide": code_mower_decisions.main,
    "devin-cli-audit": devin_cli_audit_pr.main,
    "doctor": code_mower_doctor.main,
    "fleet": code_mower_doctor_fleet.main_fleet,
    "gemini-cli": gemini_cli_audit_pr.main,
    "gate": _gate_main,
    "gate-health": code_mower_gate_health.main,
    "github-app": code_mower_github_app.main,
    "grok-build": grok_build_audit_pr.main,
    "hermes-cli": hermes_cli_audit_pr.main,
    "init": _init_main,
    "lane-delivery": code_mower_lane_delivery.main,
    "lanes": code_mower_lane_status.main,
    "local-llm": _local_llm_main,
    "mcp": code_mower_mcp_server.main,
    "migration": code_mower_migration.main,
    "merge-plan": code_mower_merge.main,
    "muse-cli": muse_cli_audit_pr.main,
    "next-steps": code_mower_next_steps.main,
    "package": _package_main,
    "plan": code_mower_work_orders.plan_main,
    "policy": _policy_main,
    "preflight": code_mower_preflight.main,
    "project-context": code_mower_work_orders.project_context_main,
    "prompts": code_mower_prompts.main,
    "productivity": _make_optional_integration_handler("productivity"),
    "providers": _providers_main,
    "release": _make_optional_integration_handler("release"),
    "replay": code_mower_replay.main,
    "reviewer-metrics": _make_optional_integration_handler("reviewer-metrics"),
    "runners": code_mower_runners.main,
    "saas-reviewer-labeler": saas_reviewer_labeler.main,
    "self-update": code_mower_self_update.main,
    "session": code_mower_session.main,
    "slack": _make_optional_integration_handler("slack"),
    "smoke": code_mower_smoke.main,
    "stats": code_mower_stats.main,
    "telemetry": _make_optional_integration_handler("telemetry"),
    "trailer-comment-labeler": trailer_comment_labeler.main,
    "tracker": _make_optional_integration_handler("tracker"),
    "upgrade": code_mower_upgrade.main,
    "work-order": code_mower_work_orders.work_order_main,
    "worker": code_mower_worker_service.main,
}


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if not raw_argv or raw_argv == ["-h"] or raw_argv == ["--help"]:
        print(_top_level_help(show_all=False), end="")
        return 0
    if raw_argv == ["--help-all"]:
        print(_top_level_help(show_all=True), end="")
        return 0

    parser = argparse.ArgumentParser(prog="code-mower", add_help=False)
    parser.add_argument("-h", "--help", action="store_true")
    parser.add_argument("--help-all", action="store_true")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in COMMAND_HANDLERS:
        subparsers.add_parser(command, add_help=False)
    args, rest = parser.parse_known_args(raw_argv)

    if args.help:
        print(_top_level_help(show_all=False), end="")
        return 0
    if args.help_all:
        print(_top_level_help(show_all=True), end="")
        return 0

    try:
        handler = COMMAND_HANDLERS[args.command]
    except KeyError as exc:  # pragma: no cover - argparse validates commands.
        raise AssertionError(f"unhandled command: {args.command}") from exc
    return handler(rest)


if __name__ == "__main__":
    raise SystemExit(main())
