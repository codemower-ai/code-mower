"""Reference Code Mower provider registry.

This module is intentionally declarative. It documents the provider/lane shape
that a future `code-mower.yml` parser should produce without making the shared
labelers know provider-specific semantics.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

from . import antigravity_cli_audit_pr
from . import local_llm_profiles
from . import vendor_families


@dataclass(frozen=True)
class LaneLabels:
    needs: str
    done: str
    blocked: str


@dataclass(frozen=True)
class ProviderLane:
    lane_id: str
    lane_type: str
    driver: str
    provider: str
    labels: LaneLabels
    adapter: str | None = None
    events: tuple[str, ...] = ()
    token_env: tuple[str, ...] = ()
    token_env_any: tuple[tuple[str, ...], ...] = ()
    result_sources: tuple[str, ...] = ()
    informational: bool = False
    merge_authority: bool = False
    enabled_by_default: bool = True
    trigger_policy: str = "label"
    spend_policy: str = "none"
    provider_config: Mapping[str, Any] = field(default_factory=dict)
    product: str | None = None
    transport: str | None = None
    vendor_family: str | None = None
    trailer_lane: str | None = None
    review_hygiene: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "provider_config", _freeze_mapping(self.provider_config))
        object.__setattr__(self, "review_hygiene", _freeze_mapping(self.review_hygiene))
        if self.vendor_family is None:
            resolved = (
                vendor_families.resolve_vendor_family(self.lane_id)
                or vendor_families.resolve_vendor_family(self.provider)
            )
            object.__setattr__(self, "vendor_family", resolved)

    @property
    def is_paid_optional(self) -> bool:
        return (
            self.spend_policy == "paid"
            and not self.enabled_by_default
            and self.trigger_policy == "manual"
        )


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return _freeze_mapping(value)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    if isinstance(value, set):
        return frozenset(_freeze_value(item) for item in value)
    return value


def _freeze_mapping(value: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType({key: _freeze_value(item) for key, item in value.items()})


def _maintained_campaign_adapter_argv(provider: str) -> tuple[str, ...]:
    """Argv template for the maintained campaign adapter of one provider-CLI lane.

    The campaign substitutes ``{python}`` (the running interpreter),
    ``{command}`` (the installed provider CLI), the campaign identity fields,
    ``{adapter_timeout}`` (the outer adapter timeout minus a margin), and
    ``{output}``. Adopters replace this per repo with ``campaign_adapter_argv``
    in ``code-mower.yml``, or disable it with ``campaign_adapter_enabled:
    false``; see docs/release-qualification.md.
    """
    return (
        "{python}",
        "-m",
        "code_mower.campaign_adapters",
        "--provider",
        provider,
        "--provider-bin",
        "{command}",
        "--python-bin",
        "{target_python}",
        "--target-runtime",
        "{target_runtime}",
        "--release-tag",
        "{release_tag}",
        "--package-spec",
        "{package_spec}",
        "--qualification-context",
        "{qualification_context}",
        "--starting-version",
        "{starting_version}",
        "--package-source",
        "{package_source}",
        "--timeout-seconds",
        "{adapter_timeout}",
        "--output",
        "{output}",
    )


REFERENCE_PROVIDERS: dict[str, ProviderLane] = {
    "codex": ProviderLane(
        lane_id="codex",
        lane_type="audit",
        driver="local_cli",
        provider="codex",
        labels=LaneLabels(
            needs="needs-codex-audit",
            done="codex-audit-done",
            blocked="codex-audit-blocked",
        ),
        token_env=("DISPATCH_TOKEN", "GITHUB_TOKEN"),
        result_sources=("trailer_comment",),
        merge_authority=True,
        provider_config={
            "command": "codex",
            "model_env_any": (
                "CODE_MOWER_CODEX_MODEL",
                "CODEX_MODEL",
                "OPENAI_MODEL",
            ),
            "doctor_probe_args": ("--version",),
            "campaign_adapter_argv": _maintained_campaign_adapter_argv("codex"),
            "campaign_adapter_timeout_seconds": 900,
            # Safe, read-only login-status command. Doctor runs it in the same
            # isolated CODEX_HOME the campaign adapter uses, so an installed CLI
            # with an unauthenticated campaign home is an owner action rather
            # than a mid-campaign adapter failure. Providers without such a
            # command declare no probe and stay capability-only.
            "campaign_auth_probe_args": ("login", "status"),
            "campaign_auth_probe_timeout_seconds": 20,
            # A nonzero exit alone does not prove a missing login: an older or
            # newer CLI without this subcommand, or a keyring/config failure,
            # also exits nonzero. Only this exact exit code plus one of these
            # narrow logged-out markers is treated as confirmed logged out;
            # every other nonzero exit degrades to a non-blocking skip.
            "campaign_auth_logged_out_exit_codes": (1,),
            "campaign_auth_logged_out_markers": (
                "not logged in",
                "not authenticated",
            ),
            # The isolated campaign home is keyring-backed by default, so a
            # headless Linux host without a desktop session keyring cannot hold
            # its login unless the operator explicitly selects the supported
            # file-backed source below.
            "campaign_auth_keyring_required": True,
            # Explicit opt-in selecting which supported isolated credential
            # source the campaign home uses. Unset keeps keyring mode. Doctor
            # and the campaign adapter resolve it through the same helper, so
            # an unsupported value fails closed in both.
            "campaign_auth_mode_env": "CODE_MOWER_CODEX_CAMPAIGN_AUTH_MODE",
        },
        review_hygiene={
            "workflow": ".github/workflows/codex-clear-stale.yml",
            "token_env": "GITHUB_TOKEN",
        },
    ),
    "claude_review": ProviderLane(
        lane_id="claude_review",
        lane_type="review",
        driver="manual",
        provider="claude",
        labels=LaneLabels(
            needs="needs-claude-review",
            done="claude-review-done",
            blocked="claude-review-blocked",
        ),
        result_sources=("post_review",),
        informational=True,
        merge_authority=False,
        trigger_policy="manual",
    ),
    "claude_audit": ProviderLane(
        lane_id="claude_audit",
        lane_type="audit",
        driver="local_cli",
        provider="claude",
        labels=LaneLabels(
            needs="needs-claude-audit",
            done="claude-audit-done",
            blocked="claude-audit-blocked",
        ),
        token_env=("DISPATCH_TOKEN", "GITHUB_TOKEN"),
        result_sources=("trailer_comment",),
        merge_authority=True,
        trailer_lane="claude",
        provider_config={
            "command": "claude",
            "model_env": "CLAUDE_AUDIT_MODEL",
            "default_model": "sonnet",
            "doctor_probe_args": (
                "--print",
                "--output-format",
                "json",
                "--no-session-persistence",
                "--setting-sources",
                "local",
                "--strict-mcp-config",
                "--mcp-config",
                '{"mcpServers":{}}',
                "--disable-slash-commands",
                "--tools",
                "",
                "--model",
                "sonnet",
                "--max-budget-usd",
                "0.25",
                "Reply with exactly: ok",
            ),
            "doctor_probe_timeout_seconds": 30,
            "doctor_probe_expect_json": True,
            "doctor_probe_expect_json_field": "result",
            "doctor_probe_expect_json_value": "ok",
            "doctor_probe_error_fields": ("is_error", "api_error_status"),
            "doctor_probe_auth_status_fields": ("api_error_status",),
            "campaign_adapter_argv": _maintained_campaign_adapter_argv("claude"),
            "campaign_adapter_timeout_seconds": 900,
        },
        review_hygiene={
            "workflow": ".github/workflows/claude-clear-stale.yml",
            "token_env": "GITHUB_TOKEN",
        },
    ),
    "devin": ProviderLane(
        lane_id="devin",
        lane_type="audit",
        driver="hosted_bridge",
        provider="devin",
        product="devin",
        transport="devin_api_v3",
        labels=LaneLabels(
            needs="needs-devin-audit",
            done="devin-audit-done",
            blocked="devin-audit-blocked",
        ),
        token_env=("DEVIN_AUDIT_LABEL_TOKEN", "GITHUB_TOKEN"),
        result_sources=("trailer_comment",),
        informational=True,
        enabled_by_default=False,
        trigger_policy="manual",
        spend_policy="paid",
        provider_config={
            "campaign_transport": "devin_api_v3",
            "campaign_required_env_all": ("DEVIN_API_KEY", "DEVIN_ORG_ID"),
            "campaign_repository_scope_env": "CODE_MOWER_DEVIN_REPOSITORIES",
            "campaign_response_timeout_seconds": 3600,
            "status": (
                "informational hosted Devin v3 Sessions API transport; "
                "not merge authority until independently calibrated; issue marker is optional audit evidence"
            ),
        },
    ),
    "greptile": ProviderLane(
        lane_id="greptile",
        lane_type="audit",
        driver="saas_event",
        provider="greptile",
        adapter="greptile",
        events=("pull_request_review", "check_run"),
        labels=LaneLabels(
            needs="needs-greptile-audit",
            done="greptile-audit-done",
            blocked="greptile-audit-blocked",
        ),
        token_env=("GREPTILE_AUDIT_LABEL_TOKEN", "GITHUB_TOKEN"),
        result_sources=("pull_request_review", "check_run"),
        informational=True,
        provider_config={
            "bot_authors": ("greptile-apps[bot]", "greptile-apps"),
            "check_runs": ({"app_slug": "greptile-apps", "name": "Greptile Review"},),
        },
    ),
    "gitar": ProviderLane(
        lane_id="gitar",
        lane_type="audit",
        driver="saas_event",
        provider="gitar",
        adapter="gitar",
        events=("issue_comment",),
        labels=LaneLabels(
            needs="needs-gitar-audit",
            done="gitar-audit-done",
            blocked="gitar-audit-blocked",
        ),
        token_env=("GITAR_AUDIT_LABEL_TOKEN", "GITHUB_TOKEN"),
        result_sources=("issue_comment",),
        informational=True,
        enabled_by_default=False,
        provider_config={
            "bot_authors": ("gitar-ai[bot]", "gitar-bot", "gitar-bot[bot]"),
        },
    ),
    "qodo": ProviderLane(
        lane_id="qodo",
        lane_type="audit",
        driver="saas_event",
        provider="qodo",
        adapter="qodo",
        events=("issue_comment",),
        labels=LaneLabels(
            needs="needs-qodo-audit",
            done="qodo-audit-done",
            blocked="qodo-audit-blocked",
        ),
        token_env=("QODO_AUDIT_LABEL_TOKEN", "GITHUB_TOKEN"),
        result_sources=("issue_comment",),
        informational=True,
        enabled_by_default=False,
        trigger_policy="manual",
        spend_policy="paid",
        provider_config={
            "bot_authors": ("qodo-code-review[bot]", "qodo-code-review"),
            "spend_policy": "never trigger automatically from the reference workflows",
        },
    ),
    "cursor_cloud_agent": ProviderLane(
        lane_id="cursor_cloud_agent",
        lane_type="audit",
        driver="hosted_bridge",
        provider="cursor_cloud_agent",
        labels=LaneLabels(
            needs="needs-cursor-cloud-agent-audit",
            done="cursor-cloud-agent-audit-done",
            blocked="cursor-cloud-agent-audit-blocked",
        ),
        token_env=("CURSOR_CLOUD_AGENT_AUDIT_LABEL_TOKEN", "GITHUB_TOKEN"),
        result_sources=("trailer_comment",),
        merge_authority=True,
        enabled_by_default=False,
        trigger_policy="manual",
        spend_policy="paid",
        provider_config={
            "bot_authors": vendor_families.GROK_BUILD_BOT_AUTHORS,
            "bot_authors_env": "CURSOR_CLOUD_AGENT_BOT_AUTHORS",
            # Real builder trigger contract: the `@cursor` mention dispatch
            # comment (see docs/lanes/cursor.md and the dispatch-lanes
            # workflow). Never BugBot/reviewer trigger text such as
            # `bugbot run` or `@cursor review`.
            "trigger_comments": ("@cursor",),
            "campaign_transport_ready_env": "CODE_MOWER_CURSOR_CLOUD_AGENT_CAMPAIGN_TRANSPORT_READY",
            "campaign_response_timeout_seconds": 3600,
            "rules_file": ".cursor/AGENT.md",
            "role": "builder",
            "capability": "work_order_execution",
            "status": (
                "hosted async builder for Grok Build (formerly Cursor) with release "
                "qualification capability; can execute work orders and package-install campaigns"
            ),
        },
    ),
    "cursor_bugbot": ProviderLane(
        lane_id="cursor_bugbot",
        lane_type="audit",
        driver="saas_event",
        provider="cursor_bugbot",
        adapter="cursor_bugbot",
        events=("issue_comment",),
        labels=LaneLabels(
            needs="needs-cursor-bugbot-audit",
            done="cursor-bugbot-audit-done",
            blocked="cursor-bugbot-audit-blocked",
        ),
        token_env=("CURSOR_BUGBOT_AUDIT_LABEL_TOKEN", "GITHUB_TOKEN"),
        result_sources=("issue_comment",),
        informational=True,
        enabled_by_default=False,
        trigger_policy="manual",
        spend_policy="paid",
        provider_config={
            "bot_authors": vendor_families.GROK_BUILD_BOT_AUTHORS,
            "bot_authors_env": "CURSOR_BUGBOT_BOT_AUTHORS",
            "trigger_comments": ("bugbot run", "@cursor review"),
            "rules_file": ".cursor/BUGBOT.md",
            "role": "reviewer",
            "capability": "code_review",
            "status": (
                "manual informational review lane for Grok Build (formerly Cursor) BugBot; "
                "review surfaces only and cannot execute package-install campaigns"
            ),
        },
    ),
    "local_llm": ProviderLane(
        lane_id="local_llm",
        lane_type="audit",
        driver="api_model",
        provider="openai_compatible",
        labels=LaneLabels(
            needs="needs-local-llm-audit",
            done="local-llm-audit-done",
            blocked="local-llm-audit-blocked",
        ),
        token_env=("LOCAL_LLM_AUDIT_LABEL_TOKEN", "LOCAL_LLM_API_KEY", "GITHUB_TOKEN"),
        result_sources=("trailer_comment",),
        informational=True,
        enabled_by_default=False,
        trigger_policy="manual",
        spend_policy="local",
        provider_config={
            "api_base_env": "LOCAL_LLM_API_BASE",
            "model_env": "LOCAL_LLM_MODEL",
            "model_env_any": ("CODE_MOWER_LOCAL_LLM_MODEL",),
            "bot_authors_env": "LOCAL_LLM_BOT_AUTHORS",
            "default_api_base": "http://localhost:1234/v1",
            "profile_env": "LOCAL_LLM_PROFILE",
            # Keep provider metadata synced with the canonical profile registry.
            "profiles": local_llm_profiles.profile_ids(),
            "status": "informational calibration lane, not merge authority",
        },
    ),
    "aider": ProviderLane(
        lane_id="aider",
        lane_type="audit",
        driver="local_cli",
        provider="aider",
        labels=LaneLabels(
            needs="needs-aider-audit",
            done="aider-audit-done",
            blocked="aider-audit-blocked",
        ),
        token_env=("AIDER_AUDIT_LABEL_TOKEN", "GITHUB_TOKEN"),
        result_sources=("trailer_comment",),
        informational=True,
        enabled_by_default=False,
        trigger_policy="manual",
        spend_policy="local",
        provider_config={
            "command": "aider",
            "mode": "review-only",
            "model_env": "AIDER_MODEL",
            "model_env_any": ("CODE_MOWER_AIDER_MODEL", "AIDER_CHAT_MODEL"),
            "api_base_env": "AIDER_API_BASE",
            "status": "optional tool lane; provider-specific invocation belongs in an adapter",
        },
    ),
    "gemini_cli": ProviderLane(
        lane_id="gemini_cli",
        lane_type="audit",
        driver="local_cli",
        provider="gemini",
        labels=LaneLabels(
            needs="needs-gemini-cli-audit",
            done="gemini-cli-audit-done",
            blocked="gemini-cli-audit-blocked",
        ),
        token_env=("GITHUB_TOKEN",),
        token_env_any=(("GEMINI_API_KEY", "GOOGLE_API_KEY"),),
        result_sources=("trailer_comment",),
        informational=True,
        enabled_by_default=False,
        trigger_policy="manual",
        spend_policy="included",
        provider_config={
            "command": "gemini",
            "command_env": "GEMINI_CLI_COMMAND",
            "model_env": "GEMINI_MODEL",
            "model_env_any": ("CODE_MOWER_GEMINI_MODEL", "GOOGLE_GENAI_MODEL"),
            "prompt_lenses": ("base-audit",),
            "doctor_probe_args": (
                "-p",
                "Reply with exactly: ok",
                "--output-format",
                "json",
                "--skip-trust",
            ),
            "doctor_probe_timeout_seconds": 45,
            "doctor_probe_expect_json": True,
            "doctor_probe_expect_json_field": "response",
            "doctor_probe_expect_json_value": "ok",
            "status": "optional third-peer CLI lane; not merge authority until calibrated",
        },
    ),
    "antigravity_cli": ProviderLane(
        lane_id="antigravity_cli",
        lane_type="audit",
        driver="local_cli",
        provider="antigravity",
        labels=LaneLabels(
            needs="needs-antigravity-cli-audit",
            done="antigravity-cli-audit-done",
            blocked="antigravity-cli-audit-blocked",
        ),
        token_env=("GITHUB_TOKEN",),
        result_sources=("trailer_comment",),
        informational=False,
        merge_authority=True,
        enabled_by_default=False,
        trigger_policy="label",
        spend_policy="included",
        trailer_lane="antigravity_cli",
        provider_config={
            "command": "agy",
            "alternate_commands": ("antigravity",),
            "command_env": "ANTIGRAVITY_CLI_COMMAND",
            "model_env": antigravity_cli_audit_pr.ANTIGRAVITY_MODEL_ENV_VARS[0],
            "model_env_any": antigravity_cli_audit_pr.ANTIGRAVITY_MODEL_ENV_VARS[1:],
            "default_model": antigravity_cli_audit_pr.DEFAULT_ANTIGRAVITY_MODEL,
            "prompt_lenses": ("base-audit",),
            "required_env_truthy": ("ANTIGRAVITY_CLI_USE_AMBIENT_HOME",),
            "doctor_probe_args": ("--version",),
            "auth": (
                "run `agy` login/install locally; set "
                "ANTIGRAVITY_CLI_USE_AMBIENT_HOME=1 to opt into local OAuth "
                "state in trusted environments"
            ),
            "status": (
                "calibrated opt-in merge-authority third-peer CLI lane "
                "(v2.1.0, 51-case seeded benchmark verified)"
            ),
            "campaign_adapter_argv": _maintained_campaign_adapter_argv("antigravity"),
            "campaign_adapter_timeout_seconds": 900,
        },
        review_hygiene={
            "workflow": ".github/workflows/antigravity-cli-clear-stale.yml",
            "token_env": "GITHUB_TOKEN",
        },
    ),
    "hermes_cli": ProviderLane(
        lane_id="hermes_cli",
        lane_type="audit",
        driver="local_cli",
        provider="hermes",
        labels=LaneLabels(
            needs="needs-hermes-cli-audit",
            done="hermes-cli-audit-done",
            blocked="hermes-cli-audit-blocked",
        ),
        token_env=("GITHUB_TOKEN",),
        result_sources=("trailer_comment",),
        informational=True,
        enabled_by_default=False,
        trigger_policy="manual",
        spend_policy="included",
        provider_config={
            "command": "hermes",
            "command_env": "HERMES_CLI_COMMAND",
            "model_env": "HERMES_INFERENCE_MODEL",
            "model_env_any": ("CODE_MOWER_HERMES_MODEL", "HERMES_MODEL"),
            "provider_env": "HERMES_PROVIDER",
            "prompt_lenses": ("base-audit",),
            "required_env_truthy": ("HERMES_CLI_USE_AMBIENT_HOME",),
            "doctor_probe_args": ("--version",),
            "auth": (
                "run `hermes setup` or provider login locally; set "
                "HERMES_CLI_USE_AMBIENT_HOME=1 to opt into local Hermes "
                "auth/session state in trusted environments"
            ),
            "status": (
                "informational Hermes Agent one-shot lane; not merge authority "
                "until calibrated and kept stateless enough for blind review"
            ),
        },
    ),
    "muse_cli": ProviderLane(
        lane_id="muse_cli",
        lane_type="audit",
        driver="local_cli",
        provider="muse",
        labels=LaneLabels(
            needs="needs-muse-audit",
            done="muse-audit-done",
            blocked="muse-audit-blocked",
        ),
        token_env=("GITHUB_TOKEN",),
        result_sources=("trailer_comment",),
        informational=True,
        enabled_by_default=False,
        trigger_policy="manual",
        spend_policy="included",
        provider_config={
            "command": "muse",
            "command_env": "MUSE_CLI_COMMAND",
            "model_env": "CODE_MOWER_MUSE_MODEL",
            "model_env_any": ("MUSE_MODEL", "META_MUSE_MODEL"),
            "prompt_transport": "jsonl_prompt_file",
            "prompt_lenses": ("base-audit",),
            "required_env_any": ("META_API_KEY", "META_API_KEY_FILE"),
            "required_env_truthy_any": ("MUSE_CLI_USE_AMBIENT_HOME",),
            "doctor_probe_args": ("--version",),
            "auth": (
                "run `muse login`, set META_API_KEY, or point "
                "META_API_KEY_FILE at a local key file. Real audit runs that "
                "inherit local login state require MUSE_CLI_USE_AMBIENT_HOME=1 "
                "in trusted environments"
            ),
            "status": (
                "experimental Muse Code lane; not merge authority until "
                "calibrated for blocker catch rate, false positives, cost, "
                "and latency"
            ),
            "campaign_adapter_argv": _maintained_campaign_adapter_argv("muse"),
            "campaign_adapter_timeout_seconds": 900,
        },
    ),
    "coderabbit_cli": ProviderLane(
        lane_id="coderabbit_cli",
        lane_type="audit",
        driver="local_cli",
        provider="coderabbit",
        labels=LaneLabels(
            needs="needs-coderabbit-cli-audit",
            done="coderabbit-cli-audit-done",
            blocked="coderabbit-cli-audit-blocked",
        ),
        token_env=("GITHUB_TOKEN",),
        result_sources=("trailer_comment",),
        informational=True,
        enabled_by_default=False,
        trigger_policy="manual",
        spend_policy="included",
        provider_config={
            "command": "coderabbit",
            "alternate_commands": ("cr",),
            "model_env_any": ("CODE_MOWER_CODERABBIT_MODEL", "CODERABBIT_MODEL"),
            "status": "optional CLI lane for local/on-demand review capture",
        },
    ),
    "grok_build": ProviderLane(
        lane_id="grok_build",
        lane_type="audit",
        driver="local_cli",
        provider="grok_build",
        labels=LaneLabels(
            needs="needs-grok-audit",
            done="grok-audit-done",
            blocked="grok-audit-blocked",
        ),
        token_env=("GITHUB_TOKEN",),
        result_sources=("trailer_comment",),
        informational=True,
        enabled_by_default=False,
        trigger_policy="manual",
        spend_policy="included",
        provider_config={
            "command": "grok",
            "command_env": "GROK_BUILD_COMMAND",
            "model_env": "CODE_MOWER_GROK_MODEL",
            "model_env_any": ("GROK_MODEL", "XAI_MODEL"),
            "prompt_transport": "prompt_file",
            "prompt_lenses": ("base-audit",),
            "required_env_any": ("XAI_API_KEY", "GROK_DEPLOYMENT_KEY", "GROK_API_KEY"),
            "required_env_truthy_any": ("GROK_BUILD_USE_AMBIENT_HOME",),
            "doctor_probe_args": (
                "-p",
                "Reply with exactly: ok",
                "--output-format",
                "json",
                "--permission-mode",
                "plan",
                "--disable-web-search",
                "--no-memory",
                "--max-turns",
                "1",
            ),
            "doctor_probe_timeout_seconds": 60,
            "doctor_probe_expect_json": True,
            "doctor_probe_expect_json_field": "text",
            "doctor_probe_expect_json_value": "ok",
            "auth": (
                "run `grok login --device-code` locally, or set XAI_API_KEY. "
                "Real audit runs that inherit local OAuth require "
                "GROK_BUILD_USE_AMBIENT_HOME=1 in trusted environments"
            ),
            "status": (
                "informational Grok Build lane; not merge authority until "
                "calibrated for blocker catch rate, false positives, cost, "
                "and latency"
            ),
        },
    ),
    "acp_bridge": ProviderLane(
        lane_id="acp_bridge",
        lane_type="audit",
        driver="local_cli",
        provider="acp",
        labels=LaneLabels(
            needs="needs-acp-audit",
            done="acp-audit-done",
            blocked="acp-audit-blocked",
        ),
        token_env=("GITHUB_TOKEN",),
        result_sources=("trailer_comment",),
        informational=True,
        enabled_by_default=False,
        trigger_policy="manual",
        spend_policy="none",
        provider_config={
            "command_env": "CODE_MOWER_ACP_COMMAND",
            "model_env": "CODE_MOWER_ACP_MODEL",
            "protocol": "agent-client-protocol",
            "prompt_lenses": ("base-audit",),
            "status": "protocol research lane; no automatic merge authority",
        },
    ),
    "devin_cli": ProviderLane(
        lane_id="devin_cli",
        lane_type="audit",
        driver="local_cli",
        provider="devin_cli",
        product="devin",
        transport="devin_cli",
        labels=LaneLabels(
            needs="needs-devin-cli-audit",
            done="devin-cli-audit-done",
            blocked="devin-cli-audit-blocked",
        ),
        token_env=("GITHUB_TOKEN",),
        result_sources=("trailer_comment",),
        informational=True,
        enabled_by_default=False,
        trigger_policy="manual",
        spend_policy="included",
        provider_config={
            "command": "devin",
            "command_env": "CODE_MOWER_DEVIN_CLI_COMMAND",
            "model_env": "CODE_MOWER_DEVIN_CLI_MODEL",
            "model_env_any": (
                "DEVIN_CLI_MODEL",
                "DEVIN_MODEL",
            ),
            "prompt_lenses": ("base-audit",),
            "doctor_probe_args": ("--version",),
            "doctor_probe_timeout_seconds": 30,
            "campaign_auth_probe_args": ("auth", "status"),
            "campaign_auth_probe_timeout_seconds": 20,
            "campaign_auth_logged_out_exit_codes": (1,),
            "campaign_auth_logged_out_markers": (
                "not authenticated",
                "not logged in",
            ),
            "campaign_auth_location_label": "ambient Devin CLI session",
            "local_cli_path_basename_only": True,
            "local_audit_eligible": True,
            "campaign_eligible": True,
            "campaign_adapter_argv": _maintained_campaign_adapter_argv("devin_cli"),
            "campaign_adapter_timeout_seconds": 900,
            "auth": (
                "run `devin auth login` in a trusted environment; doctor "
                "only reports bounded auth status and never persists the output"
            ),
            "status": (
                "informational local Devin CLI lane; not merge authority "
                "until calibrated for blocker catch rate, false positives, "
                "cost, and latency"
            ),
        },
    ),
}


def get_provider(lane_id: str) -> ProviderLane:
    return REFERENCE_PROVIDERS[lane_id]


def audit_queue_labels() -> tuple[str, ...]:
    return tuple(
        lane.labels.needs
        for lane in REFERENCE_PROVIDERS.values()
        if lane.lane_type in {"audit", "review"}
    )
