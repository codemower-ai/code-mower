#!/usr/bin/env python3
"""Maintained release-campaign adapters for local provider CLIs.

One shared qualification prompt plus small provider-specific argv builders
drive the real noninteractive command surfaces. Every provider CLI is invoked
through argv with ``shell=False``; prompts travel on stdin or a prompt file,
never through a shell. Provider stdout/stderr are parsed transiently and are
never persisted, uploaded, or echoed: only a closed, validated
``code_mower.adoptionResult.v1`` document is ever written to ``--output``.

The campaign runner invokes this module as::

    {python} -m code_mower.campaign_adapters --provider <name> \
        --provider-bin {command} --release-tag {release_tag} \
        --package-spec {package_spec} \
        --qualification-context {qualification_context} \
        --starting-version {starting_version} \
        --package-source {package_source} \
        --timeout-seconds {adapter_timeout} --output {output}

``{command}`` resolves to the installed provider CLI (the campaign refuses to
run when it is missing), ``{python}`` to the running interpreter, and
``{adapter_timeout}`` to the campaign timeout minus a margin so this adapter's
own provider timeout always fires first. The adapter never runs Code Mower's
own qualification locally and relabels it: the named provider CLI performs the
qualification described by the prompt and emits the result.

Verified noninteractive surfaces:

================= ==================== ====================================================
provider          verified CLI         invocation surface
================= ==================== ====================================================
``codex``         codex-cli 0.147.0    ``exec`` with stdin (``-``), ephemeral
                                      workspace-write approval, network config,
                                      ``--json``, schema/last-message output, ``-C``
``claude``        Claude Code 2.1.258  ``--print`` with stdin, ``--output-format json``,
                                      explicit tool/permission controls, ``--json-schema``
``antigravity``   runtime-probed       ``--print`` with a prompt file, ``--sandbox``,
                                      noninteractive approval, ``--new-project``,
                                      ``--add-dir``, ``--print-timeout``
``muse``          Muse Code 1.0.3      ``exec`` with ``--json``, ``--prompt-file``,
                                      ``--workspace``
``devin_cli``     devin 3000.6.14      ``--print`` with a prompt file, ``--sandbox``,
                                      ``--permission-mode autonomous``,
                                      ``--respect-workspace-trust false``, ``--model``
================= ==================== ====================================================

Auth and home behavior follow each provider's existing wrapper: ambient login
state is used as-is, credentials are never copied into prompts or state, and
Antigravity/Muse refuse to run without their ambient-home opt-in or a
provider key, exactly like the audit wrappers.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from code_mower import antigravity_cli_audit_pr as code_mower_antigravity_cli
    from code_mower import gemini_cli_audit_pr as code_mower_gemini_cli
    from code_mower import muse_cli_audit_pr as code_mower_muse_cli
    from code_mower.migration_install import PACKAGE_INSTALL_FAILURE_REASONS
    from code_mower.provider_runners import (
        DEFAULT_HOME_ENV_KEYS,
        build_allowlisted_child_env,
    )
    from code_mower.release_qualify import (
        ADOPTION_RESULT_SCHEMA,
        DEFAULT_PACKAGE_SOURCE,
        PRODUCTION_PYPI_INDEX_URL,
        TESTPYPI_INDEX_URL,
        _parse_exact_package_spec,
        _validate_package_source,
        _validate_qualification_context,
        _validate_starting_version,
        _validate_tag_format,
        _version_key,
        validate_adoption_result_payload,
    )
else:
    from . import antigravity_cli_audit_pr as code_mower_antigravity_cli
    from . import gemini_cli_audit_pr as code_mower_gemini_cli
    from . import muse_cli_audit_pr as code_mower_muse_cli
    from .migration_install import PACKAGE_INSTALL_FAILURE_REASONS
    from .provider_runners import DEFAULT_HOME_ENV_KEYS, build_allowlisted_child_env
    from .release_qualify import (
        ADOPTION_RESULT_SCHEMA,
        DEFAULT_PACKAGE_SOURCE,
        PRODUCTION_PYPI_INDEX_URL,
        TESTPYPI_INDEX_URL,
        _parse_exact_package_spec,
        _validate_package_source,
        _validate_qualification_context,
        _validate_starting_version,
        _validate_tag_format,
        _version_key,
        validate_adoption_result_payload,
    )

SUPPORTED_ADAPTER_PROVIDERS = ("codex", "claude", "antigravity", "muse", "devin_cli")

#: CLI versions the argv shapes above were verified against. Newer CLIs keep
#: working while the flags exist; a removed flag fails closed here.
VERIFIED_CLI_VERSIONS = {
    "codex": "codex-cli 0.147.0",
    "claude": "Claude Code 2.1.258",
    "muse": "Muse Code 1.0.3",
    "devin_cli": "devin 3000.6.14",
}

#: Outer campaign timeout minus this margin is the provider subprocess budget,
#: so the adapter's own timeout always fires before the campaign kills it.
INNER_TIMEOUT_MARGIN_SECONDS = 30
DEFAULT_PROVIDER_TIMEOUT_SECONDS = 870

CODEX_MODEL_ENV_NAMES = ("CODE_MOWER_CODEX_MODEL", "CODEX_MODEL", "OPENAI_MODEL")
CODEX_CAMPAIGN_HOME_ENV = "CODE_MOWER_CODEX_CAMPAIGN_HOME"

#: Selects which supported Codex credential store the isolated campaign home
#: uses. Unset means :data:`CODEX_AUTH_MODE_KEYRING`, so an existing adopter
#: keeps the released keyring-only behaviour with no configuration change.
CODEX_CAMPAIGN_AUTH_MODE_ENV = "CODE_MOWER_CODEX_CAMPAIGN_AUTH_MODE"

#: Verified against the maintained Codex CLI's published configuration schema
#: (``codex-rs/core/config.schema.json``, ``AuthCredentialsStoreMode``), which
#: declares exactly four ``cli_auth_credentials_store`` values:
#:
#: * ``file``     -- "Persist credentials in CODEX_HOME/auth.json."
#: * ``keyring``  -- "Persist credentials in the keyring. Fail if unavailable."
#: * ``auto``     -- "Use keyring when available; otherwise, fall back to a
#:   file in CODEX_HOME."
#: * ``ephemeral`` -- "Store credentials in memory only for the current
#:   process."
#:
#: Code Mower supports only the two modes that name one explicit, durable
#: credential source. ``auto`` is refused because its silent keyring-to-file
#: fallback means the operator cannot know which source a campaign actually
#: used, and ``ephemeral`` is refused because it cannot survive the login step
#: that precedes a campaign, let alone a restart.
CODEX_AUTH_MODE_KEYRING = "keyring"
CODEX_AUTH_MODE_FILE = "file"
SUPPORTED_CODEX_AUTH_MODES = (CODEX_AUTH_MODE_KEYRING, CODEX_AUTH_MODE_FILE)
DEFAULT_CODEX_AUTH_MODE = CODEX_AUTH_MODE_KEYRING
#: Why each remaining maintained CLI mode is not a Code Mower campaign source.
REFUSED_CODEX_AUTH_MODES = {
    "auto": "silently falls back between keyring and file credential sources",
    "ephemeral": "keeps credentials in memory only and cannot survive a restart",
}

#: The maintained CLI persists a ``file``-mode credential here, relative to
#: ``CODEX_HOME``. Code Mower never reads, copies, or emits its contents; it
#: only enforces the permissions of the containing isolated home.
CODEX_CAMPAIGN_AUTH_FILENAME = "auth.json"

#: Restricted provider configuration shared by every supported auth mode: the
#: agent may read a minimal system root and write only its disposable
#: workspace, and every other path starts denied. File mode does not relax any
#: of it, so the credential it adds to the isolated home sits behind the same
#: root deny plus the home's own ``0700``/``0600`` POSIX permissions.
CODEX_CAMPAIGN_PERMISSIONS_CONFIG = """[permissions.campaign.filesystem]
\":root\" = \"deny\"
\":minimal\" = \"read\"
\":workspace_roots\" = \"write\"

[permissions.campaign.network]
enabled = true
"""

#: ``secret_auth_storage`` selects the keyring *backend kind* in the maintained
#: CLI, so it is written only for keyring mode and carries no meaning for a
#: file-backed home.
CODEX_CAMPAIGN_KEYRING_FEATURES = """[features]
secret_auth_storage = true
"""


def build_codex_campaign_config(auth_mode: str = DEFAULT_CODEX_AUTH_MODE) -> str:
    """Return the non-secret isolated campaign config for one supported mode.

    Both modes keep the identical workspace-containment and root-deny policy;
    only the declared credential store differs.
    """
    if auth_mode not in SUPPORTED_CODEX_AUTH_MODES:
        raise ValueError("unsupported isolated campaign auth mode")
    sections = [
        f'cli_auth_credentials_store = "{auth_mode}"\ndefault_permissions = "campaign"\n'
    ]
    if auth_mode == CODEX_AUTH_MODE_KEYRING:
        sections.append(CODEX_CAMPAIGN_KEYRING_FEATURES)
    sections.append(CODEX_CAMPAIGN_PERMISSIONS_CONFIG)
    return "\n".join(sections)


#: Released keyring-mode rendering, unchanged by the file-mode addition.
CODEX_CAMPAIGN_CONFIG = build_codex_campaign_config(CODEX_AUTH_MODE_KEYRING)


def resolve_codex_campaign_auth_mode(env: Mapping[str, str] | None = None) -> str:
    """Return the explicitly selected isolated campaign credential store.

    An unset or empty selection is :data:`DEFAULT_CODEX_AUTH_MODE`, so the
    released keyring behaviour is what an adopter who never opts in keeps. Any
    other value -- including a maintained CLI mode Code Mower does not support
    -- raises, so an unsupported mode fails closed in the adapter and can never
    become a doctor readiness pass.
    """
    current_env = os.environ if env is None else env
    raw = str(current_env.get(CODEX_CAMPAIGN_AUTH_MODE_ENV, "") or "").strip().lower()
    if not raw:
        return DEFAULT_CODEX_AUTH_MODE
    if raw in SUPPORTED_CODEX_AUTH_MODES:
        return raw
    reason = REFUSED_CODEX_AUTH_MODES.get(raw)
    if reason:
        raise ValueError(f"unsupported isolated campaign auth mode: {reason}")
    raise ValueError("unsupported isolated campaign auth mode")
CLAUDE_MODEL_ENV_NAME = "CLAUDE_AUDIT_MODEL"
CLAUDE_DEFAULT_MODEL = "sonnet"
CLAUDE_BUDGET_ENV_NAME = "CLAUDE_AUDIT_MAX_BUDGET_USD"
CLAUDE_DEFAULT_MAX_BUDGET_USD = "5.00"
#: Domains the Claude campaign adapter's sandbox may reach for package
#: downloads, keyed by the closed ``package_source`` vocabulary. ``testpypi``
#: adds the canonical TestPyPI file-serving domains on top of the production
#: ones, since a verified candidate's dependencies resolve from production
#: PyPI in a separate install step.
CLAUDE_SANDBOX_ALLOWED_DOMAINS: dict[str, tuple[str, ...]] = {
    "pypi": ("pypi.org", "files.pythonhosted.org"),
    "testpypi": (
        "pypi.org",
        "files.pythonhosted.org",
        "test.pypi.org",
        "test-files.pythonhosted.org",
    ),
}


def _claude_sandbox_settings(package_source: str) -> dict[str, Any]:
    """Build the Claude campaign adapter's sandbox settings for one package source."""
    allowed_domains = CLAUDE_SANDBOX_ALLOWED_DOMAINS.get(
        package_source, CLAUDE_SANDBOX_ALLOWED_DOMAINS[DEFAULT_PACKAGE_SOURCE]
    )
    return {
        "permissions": {"allow": ["Bash"]},
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {"denyRead": ["~"], "denyWrite": ["~"]},
            "network": {"allowedDomains": list(allowed_domains)},
        },
    }


#: Strips ambient pip configuration from the disposable qualification install:
#: no inherited index URLs, no user/site pip configuration file, and pip's own
#: ``--isolated`` mode for every other ambient setting.
PIP_AMBIENT_CONFIG_STRIP = "env -u PIP_INDEX_URL -u PIP_EXTRA_INDEX_URL PIP_CONFIG_FILE=/dev/null"
PIP_ISOLATED_BASE = f"{PIP_AMBIENT_CONFIG_STRIP} .venv/bin/python -m pip --isolated"
PIP_DEFAULT_BASE = ".venv/bin/python -m pip"
#: pip 24.2+ verifies certificates through the platform trust store. On macOS
#: that path calls Security.framework, which the maintained strict Claude OS
#: sandbox denies (``OSStatus -26276``) even with the package index allowlisted.
#: ``legacy-certs`` keeps TLS verification fully enabled: it only moves pip back
#: to its bundled certifi trust store, which needs no Security.framework call.
PIP_LEGACY_CERTS_FLAG = "--use-deprecated=legacy-certs"


def claude_macos_certificate_path_required(provider: str, *, platform_system: str = "") -> bool:
    """True only for a Claude campaign run on macOS.

    This is the exact scope of the upstream Claude Code macOS sandbox
    certificate-validation defect. Linux Claude runs and every other provider
    keep pip's default certificate path.
    """
    system = platform_system or platform.system()
    return provider == "claude" and system.strip().lower() == "darwin"


def build_qualification_pip_command(
    *,
    provider: str,
    package_source: str = DEFAULT_PACKAGE_SOURCE,
    platform_system: str = "",
) -> str:
    """Return the pip command the qualification prompt tells the agent to run.

    A macOS Claude run always gets the ambient-configuration strip as well as
    :data:`PIP_LEGACY_CERTS_FLAG`, so the certificate path is chosen by this
    adapter rather than by whatever pip configuration happens to be on the
    host.
    """
    legacy_certs = claude_macos_certificate_path_required(
        provider, platform_system=platform_system
    )
    if package_source == "testpypi" or legacy_certs:
        command = PIP_ISOLATED_BASE
    else:
        command = PIP_DEFAULT_BASE
    if legacy_certs:
        command = f"{command} {PIP_LEGACY_CERTS_FLAG}"
    return command


ANTIGRAVITY_MODEL_ENV_NAMES = ("CODE_MOWER_ANTIGRAVITY_MODEL", "ANTIGRAVITY_MODEL")
ANTIGRAVITY_AMBIENT_HOME_ENV = "ANTIGRAVITY_CLI_USE_AMBIENT_HOME"
MUSE_MODEL_ENV_NAMES = ("CODE_MOWER_MUSE_MODEL", "MUSE_MODEL", "META_MUSE_MODEL")
MUSE_REASONING_ENV_NAMES = ("CODE_MOWER_MUSE_REASONING_EFFORT", "MUSE_REASONING_EFFORT")
MUSE_AMBIENT_HOME_ENV = "MUSE_CLI_USE_AMBIENT_HOME"
MUSE_DEFAULT_MAX_MODEL_STEPS = 12
DEVIN_MODEL_ENV_NAMES = ("CODE_MOWER_DEVIN_CLI_MODEL", "DEVIN_CLI_MODEL", "DEVIN_MODEL")
DEVIN_DEFAULT_MODEL = "swe"
ADAPTER_ENV_ALLOWLIST = (
    "PATH",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "USER",
    "LOGNAME",
    "SHELL",
    # Linux Secret Service/keyring coordinates. These identify the local
    # session bus; they are not credentials and are required for Codex's
    # keyring-only campaign home to retrieve its stored login.
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_RUNTIME_DIR",
)

#: The allowlisted names above that exist only to reach a Secret Service
#: keyring. A campaign home that does not use a keyring does not get them.
KEYRING_SESSION_ENV_NAMES = ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR")

#: Full closed validator schema. This is the authoritative shape used by
#: :func:`code_mower.release_qualify.validate_adoption_result_payload` and by
#: providers whose structured-output layer accepts JSON Schema conditionals.
#: Codex uses :func:`build_codex_response_format_schema` instead, because the
#: OpenAI structured-output endpoint rejects ``if``/``then``/``else`` keywords
#: inside ``steps.items``.
ADOPTION_RESULT_JSON_SCHEMA: dict[str, Any] = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "title": "code_mower.adoptionResult.v1",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema",
        "timestamp_utc",
        "release_tag",
        "package_identity",
        "normalized_version",
        "qualification_context",
        "starting_version",
        "ending_version",
        "provider",
        "executor",
        "host_class",
        "runtime_class",
        "execution_state",
        "elapsed_seconds",
        "outcome",
        "steps",
    ],
    "properties": {
        "schema": {"type": "string"},
        "timestamp_utc": {"type": "string"},
        "release_tag": {"type": "string"},
        "package_identity": {"type": "string"},
        "normalized_version": {"type": "string"},
        "qualification_context": {
            "type": "string",
            "enum": ["cold_install", "upgrade", "unknown"],
        },
        "starting_version": {"type": "string"},
        "ending_version": {"type": "string"},
        "provider": {"type": "string"},
        "executor": {"type": "string"},
        "host_class": {
            "type": "string",
            "enum": ["local", "ci", "github_actions", "unknown"],
        },
        "runtime_class": {"type": "string"},
        "execution_state": {"type": "string", "enum": ["planned", "executed"]},
        "elapsed_seconds": {"type": "number", "minimum": 0},
        "outcome": {
            "type": "string",
            "enum": ["pass", "pass_with_warnings", "fail", "incomplete"],
        },
        "steps": {
            "type": "array",
            "minItems": 1,
            "maxItems": 32,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "id",
                    "status",
                    "elapsed_seconds",
                    "warning_count",
                    "owner_action_count",
                ],
                "properties": {
                    "id": {
                        "type": "string",
                        "description": (
                            "Built-in qualification step id (board, doctor, "
                            "lanes_status, overhead, package_install) or a namespaced "
                            "<namespace>__<name> provider extension"
                        ),
                        "pattern": (
                            "^(board|doctor|lanes_status|overhead|package_install|"
                            "[a-z][a-z0-9_]{0,31}__[a-z][a-z0-9_]{0,31})$"
                        ),
                    },
                    "status": {
                        "type": "string",
                        "enum": ["pass", "fail", "warn", "unavailable", "planned"],
                    },
                    "elapsed_seconds": {"type": "number", "minimum": 0},
                    "warning_count": {"type": "integer", "minimum": 0},
                    "owner_action_count": {"type": "integer", "minimum": 0},
                    "failure_reason": {
                        "type": "string",
                        "enum": sorted(PACKAGE_INSTALL_FAILURE_REASONS),
                        "description": (
                            "Optional closed failure classification for failed package_install steps. "
                            "One of: network, package_index, runtime, sandbox_permission, unknown. "
                            "Omitted for pass/warn/unavailable/planned. Never raw output, paths, or secrets."
                        ),
                    },
                },
                "if": {
                    "properties": {
                        "id": {"const": "package_install"},
                        "status": {"const": "fail"},
                    },
                    "required": ["id", "status"],
                },
                "then": {},
                "else": {
                    "properties": {
                        "failure_reason": False,
                    },
                },
            },
        },
    },
}


def build_codex_response_format_schema() -> dict[str, Any]:
    """Return an OpenAI structured-output compatible subset of the adoption-result schema.

    The full :data:`ADOPTION_RESULT_JSON_SCHEMA` remains authoritative for
    local closed validation, including the conditional rule that
    ``failure_reason`` is only permitted on a failed ``package_install`` step.
    Codex receives this relaxed schema because the OpenAI structured-output
    endpoint rejects ``if``/``then``/``else`` keywords inside ``steps.items`` and
    requires every declared object property to be ``required``. To keep the
    field optional in practice, ``failure_reason`` is a required nullable
    field; any ``null`` values are stripped before the closed validator runs.
    The local validator rejects any misuse the provider-relaxed schema allows.
    """
    schema = copy.deepcopy(ADOPTION_RESULT_JSON_SCHEMA)
    step_schema = schema["properties"]["steps"]["items"]
    step_schema.pop("if", None)
    step_schema.pop("then", None)
    step_schema.pop("else", None)
    # Structured outputs require every declared property to be required.
    # Represent the optional failure_reason as a required nullable field.
    step_properties = step_schema["properties"]
    step_properties["failure_reason"] = {
        "description": (
            "Required nullable closed failure classification. Either one of: "
            f"{', '.join(sorted(PACKAGE_INSTALL_FAILURE_REASONS))}, or null when "
            "the step is not a failed package_install. Never raw output, paths, or secrets."
        ),
        "anyOf": [
            {"type": "string", "enum": sorted(PACKAGE_INSTALL_FAILURE_REASONS)},
            {"type": "null"},
        ],
    }
    step_required = set(step_schema.get("required", []))
    step_required.add("failure_reason")
    step_schema["required"] = sorted(step_required)
    return schema


def _env_flag_enabled(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _first_env_value(names: Sequence[str]) -> str:
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def build_qualification_prompt(
    *,
    provider: str,
    release_tag: str,
    package_spec: str,
    package_identity: str,
    normalized_version: str,
    qualification_context: str,
    starting_version: str,
    package_source: str = DEFAULT_PACKAGE_SOURCE,
    python_bin: str = "python3",
    target_runtime: str = "",
    platform_system: str = "",
) -> str:
    """Build the shared release-qualification prompt for one provider run.

    The prompt carries only campaign identity (provider, tag, spec, context,
    versions, source). It never includes credentials, home-directory paths,
    tokens, or local checkout paths: the agent works in a fresh disposable
    directory it creates itself. ``package_source`` is the closed vocabulary
    (``pypi``/``testpypi``); when it is ``testpypi`` the prompt keeps candidate
    retrieval exclusive to TestPyPI, wheel-only (``--only-binary :all:``, so no
    sdist build backend is ever resolved from the candidate index), and
    dependency resolution exclusive to production PyPI. ``platform_system``
    defaults to the running host and exists so the macOS-only Claude
    certificate path is testable off macOS.
    """
    python_cmd = shlex.quote(python_bin or "python3")
    legacy_certs = claude_macos_certificate_path_required(
        provider, platform_system=platform_system
    )
    pip = build_qualification_pip_command(
        provider=provider,
        package_source=package_source,
        platform_system=platform_system,
    )
    if package_source == "testpypi":
        steps = [
            "1. In the current disposable directory, run "
            f"`{python_cmd} -m venv .venv`. Use only `.venv/bin/python` and installed "
            "entry points for the remaining steps."
        ]
        step_number = 2
        if qualification_context == "upgrade":
            steps.append(
                f'{step_number}. Install the starting version from production PyPI with '
                f'`{pip} install --index-url "{PRODUCTION_PYPI_INDEX_URL}" '
                f'{package_identity}=={starting_version}`.'
            )
            step_number += 1
        steps.extend(
            [
                f"{step_number}. Create an empty `candidate` directory, then download the "
                f"candidate only with `{pip} download --no-deps --only-binary :all: "
                f'--no-cache-dir --index-url "{TESTPYPI_INDEX_URL}" --dest candidate '
                f'"{package_spec}"`. Runtime qualification is wheel-only: never drop '
                "`--only-binary :all:` or build from a source archive.",
                f"{step_number + 1}. Before installing, fail closed unless `candidate` contains "
                "exactly one wheel (`.whl`) and its normalized distribution name and "
                f"version are exactly `{package_identity}` and `{normalized_version}`.",
                f"{step_number + 2}. Install that verified local artifact path with `{pip} install "
                f'--index-url "{PRODUCTION_PYPI_INDEX_URL}" '
                f"candidate/<verified-wheel>`. "
                "Do not provide a non-empty `--extra-index-url` or install the release spec "
                "from a combined index.",
            ]
        )
        install_plan = "\n".join(steps)
        verification_step = step_number + 3
    elif qualification_context == "upgrade":
        install_plan = (
            "1. In the current disposable directory, run "
            f"`{python_cmd} -m venv .venv`. Use only `.venv/bin/python` and installed "
            "entry points for the remaining steps.\n"
            f"2. Install the starting version with `{pip} install"
            " "
            f"{package_identity}=={starting_version}` to rehearse "
            f"an upgrade from exactly that version.\n"
            f'3. Upgrade with `{pip} install "{package_spec}"`.'
        )
        verification_step = 4
    else:
        install_plan = (
            "1. In the current disposable directory, run "
            f"`{python_cmd} -m venv .venv`. Use only `.venv/bin/python` and installed "
            "entry points for the remaining steps.\n"
            f"2. Install the exact release with `{pip} install"
            f' "{package_spec}"`. No other version is acceptable.'
        )
        verification_step = 4
    lines = [
        f"You are the {provider} release-qualification agent for Code Mower.",
        "Qualify exactly one release in the current disposable workspace.",
        "Code Mower already created this workspace; do not create or change into",
        "another temporary directory. Do not read or modify",
        "any existing checkout, home directory, credential file, or environment",
        "variable holding a secret. Never print secrets, tokens, file paths,",
        "commands you ran, or raw logs in your final answer.",
    ]
    if provider == "devin_cli":
        # Devin Autonomous+sandbox cannot approve dedicated file write/edit tool
        # calls non-interactively; the shell is the only available file surface.
        lines.extend(
            [
                "Perform every file creation and edit through shell commands only;",
                "dedicated file write/edit tools cannot be approved in this unattended",
                "run and any call to them ends the session without a result.",
            ]
        )
    if legacy_certs:
        # macOS-only Claude sandbox defect: pip's default trust store calls
        # Security.framework, which this sandbox denies (OSStatus -26276).
        lines.extend(
            [
                "Every pip command in the procedure below already carries "
                f"`{PIP_LEGACY_CERTS_FLAG}`, because pip's default macOS trust",
                "store is unreachable from this sandbox. Certificate verification",
                "stays fully enabled; only the trust store changes. If this pip",
                "build rejects that option as an invalid choice, rerun the identical",
                "command without it and change nothing else. Never add",
                "`--trusted-host`, never disable or skip TLS verification, and never",
                "run any command outside the sandbox. If an install still fails",
                "certificate verification, report the `package_install` step with",
                "`failure_reason` `network`: a certificate-validation failure is",
                "always `network`, never `sandbox_permission` and never",
                "`package_index`. Use `package_index` only for an index response",
                "that is not a certificate failure, such as a 404 or a missing",
                "version.",
            ]
        )
    lines.extend(
        [
            "",
            "Binding (echo these values back exactly in your result):",
            f"- provider: {provider}",
            f"- executor: {provider}",
            f"- release_tag: {release_tag}",
            f"- package_identity: {package_identity}",
            f"- normalized_version: {normalized_version}",
            f"- package_spec: {package_spec}",
            f"- qualification_context: {qualification_context}",
            f"- starting_version: {starting_version if starting_version else '(empty)'}",
            f"- package_source: {package_source}",
        ]
    )
    if target_runtime:
        lines.append(f"- target_runtime: {target_runtime}")
    if provider == "claude":
        lines.extend(
            [
                "",
                "Claude timing arithmetic (mandatory): report every step elapsed_seconds",
                "as a non-negative integer number of seconds. Include an overhead step for",
                "measured setup or serialization time outside the named checks. Set the",
                "top-level elapsed_seconds to the exact arithmetic sum of the numeric step",
                "elapsed_seconds values you emit; never use a separately measured or",
                "estimated total. Before responding, add those emitted values again and",
                "confirm exact equality.",
            ]
        )
    lines.extend(
        [
            "",
            "Procedure (measure wall-clock seconds for each step):",
        install_plan,
        f"{verification_step}. Assert the installed {package_identity} version is exactly",
        f"   {normalized_version}, using `.venv/bin/python -c` and",
        "   `importlib.metadata.version` to read installed metadata.",
        f"{verification_step + 1}. Smoke-check the installed distribution using its `.venv/bin/`",
        "   entry point (for code-mower run `.venv/bin/code-mower --help` and",
        "   `.venv/bin/code-mower doctor --help`) and confirm the",
        "   operational surfaces respond.",
        f"{verification_step + 2}. Report failures honestly: a failed step has status fail and the",
        "   overall outcome follows the rule below. Never invent timings or",
        "   claim work you did not perform.",
        "",
        "Final answer: output ONLY one JSON object with schema",
        "code_mower.adoptionResult.v1 and exactly these fields:",
        "schema, timestamp_utc, release_tag, package_identity,",
        "normalized_version, qualification_context, starting_version,",
        "ending_version, provider, executor, host_class, runtime_class,",
        "execution_state, elapsed_seconds, outcome, steps.",
        "Rules: schema is code_mower.adoptionResult.v1; timestamp_utc is a UTC",
        "timestamp like 2026-09-04T08:00:00Z; qualification_context is one of",
        "cold_install, upgrade, unknown; execution_state is executed;",
        f"ending_version is exactly {normalized_version}, without a leading v,",
        "on pass/pass_with_warnings (and is empty on an incomplete run);",
        "host_class is one of local, ci, github_actions, unknown;",
        (
            f"runtime_class is exactly {target_runtime}; provider and"
            if target_runtime
            else "runtime_class is python_<major>.<minor>; provider and"
        ),
        "executor are lowercase safe identifiers; steps is a non-empty list of",
        "{id, status, elapsed_seconds, warning_count, owner_action_count} with an",
        "optional failure_reason on a failed package_install step and nowhere else.",
        "A failed package_install step must carry exactly one failure_reason:",
        "network for connection or TLS failures (connection refused, timeout,",
        "DNS, SSL or certificate validation), package_index for a missing version",
        "or 404 from the package index, runtime for Python or dependency",
        "incompatibility (unsupported Python version, missing module, conflicting",
        "dependencies), sandbox_permission for permission, disk, or sandbox",
        "denials (permission denied, disk full, read-only filesystem). Use",
        "unknown only for a command that was actually attempted and cannot be",
        "classified from local diagnostics. Report only the closed reason word;",
        "never include raw output, logs, paths, commands, source, diffs,",
        "transcripts, or secrets. Step id is",
        "one of board, doctor, lanes_status, overhead, package_install or a namespaced",
        "<namespace>__<name> provider extension (both halves lowercase safe",
        "identifiers); any other id is rejected. Status is one of",
        "pass, fail, warn, unavailable, planned. A step with a",
        "nonzero warning_count must use status warn. Derive outcome only from",
        "the step status strings: fail if any status is fail;",
        "pass_with_warnings if any status is warn or unavailable; otherwise",
        "pass. In particular, all-pass steps require outcome pass. No extra",
        "fields, no prose, no fences. Set total elapsed_seconds to the sum of",
        "the step elapsed_seconds values (within one second for rounding).",
    ])
    return "\n".join(lines) + "\n"


def build_codex_argv(
    *,
    codex_bin: str,
    schema_path: str,
    last_message_path: str,
    workdir: str,
    model: str = "",
) -> list[str]:
    """Argv for ``codex exec``: stdin prompt, JSONL events, output schema.

    The agent works in the disposable ``workdir`` (``-C``). The
    ``--approve-for-me`` route supplies Codex's workspace-write sandbox so it
    can create a virtualenv, install the release, and run smoke checks there.
    Outbound network access is enabled inside that sandbox so it can download
    packages; it is not domain-restricted. The run stays ephemeral and
    workspace-isolated -- never
    ``danger-full-access``. The final
    agent message is additionally written by Codex itself to
    ``last_message_path`` (``--output-last-message``); that file is parsed
    transiently and never leaves the adapter's temporary directory.
    """
    argv = [
        codex_bin,
        "exec",
        "--ephemeral",
        "--approve-for-me",
        "-c",
        "sandbox_workspace_write.network_access=true",
        "--skip-git-repo-check",
        "--json",
        "--output-schema",
        schema_path,
        "--output-last-message",
        last_message_path,
        "-C",
        workdir,
    ]
    if model:
        argv.extend(["--model", model])
    argv.append("-")
    return argv


def build_claude_argv(
    *,
    claude_bin: str,
    model: str,
    max_budget_usd: str,
    schema_json: str,
    workspace_dir: str = "",
    package_source: str = DEFAULT_PACKAGE_SOURCE,
) -> list[str]:
    """Argv for ``claude --print``: stdin prompt, single JSON envelope.

    Mirrors the audit wrapper's isolation flags: no session persistence,
    local settings only, an empty MCP config, and no slash commands. The
    agent gets exactly one tool -- ``Bash`` -- inside Claude's OS-level
    sandbox. Sandboxed commands are auto-approved, the sandbox must be
    available, its unsandboxed escape hatch is disabled, home reads/writes are
    denied, and network access is limited to the package index for the
    requested closed ``package_source`` (production PyPI, plus TestPyPI's
    fixed file-serving domains when qualifying a TestPyPI candidate). The
    disabled escape hatch makes anything outside that boundary fail closed.
    """
    argv = [
        claude_bin,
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
        "--restricted",
        "--tools",
        "Bash",
        "--settings",
        json.dumps(
            _claude_sandbox_settings(package_source), separators=(",", ":"), sort_keys=True
        ),
    ]
    if workspace_dir:
        argv.extend(["--add-dir", workspace_dir])
    argv.extend(
        [
            "--model",
            model,
            "--max-budget-usd",
            max_budget_usd,
            "--json-schema",
            schema_json,
        ]
    )
    return argv


def build_antigravity_argv(
    *,
    agy_bin: str,
    workspace_dir: str,
    prompt_file: str,
    timeout_seconds: int,
    model: str = "",
) -> list[str]:
    """Argv for ``agy --print`` with prompt-file transport and project isolation.

    Mirrors the Antigravity audit wrapper (via the Gemini CLI wrapper): the
    prompt lives in a file inside the workspace and the agent is pointed at it
    with a short instruction, sandboxed to that workspace. Headless agy cannot
    prompt for command permission, so permission checks are auto-approved only
    inside that retained sandbox. Every qualification run passes
    ``--new-project`` so the session executes inside a fresh project boundary
    and never inherits active conversations or resume semantics.
    """
    argv = [
        agy_bin,
        "--sandbox",
        "--dangerously-skip-permissions",
        "--new-project",
        "--add-dir",
        workspace_dir,
        "--print-timeout",
        f"{timeout_seconds}s",
    ]
    if model:
        argv.extend(["--model", model])
    argv.extend(
        [
            "--print",
            f"Read {prompt_file} from the allowed workspace. Follow it as "
            "the complete Code Mower release-qualification prompt. Return only "
            "the requested JSON result.",
        ]
    )
    return argv


def build_muse_argv(
    *,
    muse_bin: str,
    prompt_file: str,
    workspace_dir: str,
    max_model_steps: int,
    model: str = "",
    reasoning_effort: str = "",
    api_key_via_stdin: bool = False,
) -> list[str]:
    """Argv for ``muse exec``: JSONL events with a prompt file.

    Meta provider, no approvals (headless), and policy-gated workspace tools
    rooted at the disposable workspace. The managed shell and workspace
    writes stay enabled -- every qualification step (virtualenv, install,
    version read-back, smoke checks) executes commands there -- while the
    workspace sandbox, no foreign personal context, no session log, and
    disabled web tools keep the run isolated.
    """
    argv = [
        muse_bin,
        "exec",
        "--json",
        "--prompt-file",
        prompt_file,
        "--workspace",
        workspace_dir,
        "--provider",
        "meta",
        "--approval-mode",
        "never",
        "--disable-web-tools",
        "--no-foreign-personal-context",
        "--no-session-log",
        "--max-model-steps",
        str(max(1, max_model_steps)),
    ]
    if api_key_via_stdin:
        argv.append("--api-key-stdin")
    if model:
        argv.extend(["--model", model])
    if reasoning_effort:
        argv.extend(["--reasoning-effort", reasoning_effort])
    return argv


def build_devin_argv(
    *,
    devin_bin: str,
    prompt_file: str,
    model: str = "",
) -> list[str]:
    """Argv for ``devin --print`` with prompt-file transport and OS sandbox.

    The workspace is scoped by the caller through ``subprocess.run(cwd=...)``;
    ``prompt_file`` is passed relative to that cwd. The real Devin CLI has no
    separate workspace flag, so none is emitted. Noninteractive ``--print``
    cannot show the workspace-trust prompt, so the adapter passes
    ``--respect-workspace-trust false``. The least-permissive unattended
    posture that can still create a venv, install the candidate, and run smoke
    checks is ``--sandbox`` with ``--permission-mode autonomous``; the OS
    sandbox bounds filesystem and network access while auto-approving the shell
    commands the qualification prompt requires. Conversation export is never
    requested.
    """
    argv = [
        devin_bin,
        "--print",
        "--prompt-file",
        prompt_file,
        "--respect-workspace-trust",
        "false",
        "--model",
        model or _first_env_value(DEVIN_MODEL_ENV_NAMES) or DEVIN_DEFAULT_MODEL,
        "--sandbox",
        "--permission-mode",
        "autonomous",
    ]
    return argv


# ----- Transient result extraction (never persisted) -----


def _extract_claude_result(stdout: str) -> dict[str, Any] | None:
    """Pull the adoption result out of a Claude ``--output-format json`` envelope."""
    try:
        envelope = json.loads(stdout)
    except json.JSONDecodeError:
        envelope = None
    if isinstance(envelope, Mapping):
        if envelope.get("is_error") is True:
            return None
        structured = envelope.get("structured_output")
        if isinstance(structured, Mapping):
            return dict(structured)
        result = envelope.get("result")
        if isinstance(result, Mapping):
            return dict(result)
        if isinstance(result, str) and result.strip():
            parsed = code_mower_gemini_cli.parse_response_json(result)
            if parsed is not None:
                return parsed
        return None
    return code_mower_gemini_cli.parse_response_json(stdout)


def _extract_antigravity_result(stdout: str) -> dict[str, Any] | None:
    """Pull the adoption result out of ``agy --print`` output.

    Mirrors the audit wrapper's parse order: a JSON envelope's ``response``
    field first, then the whole output as JSON.
    """
    try:
        envelope = json.loads(stdout)
    except json.JSONDecodeError:
        envelope = None
    if isinstance(envelope, Mapping):
        response = envelope.get("response")
        if isinstance(response, Mapping):
            return dict(response)
        if isinstance(response, str) and response.strip():
            parsed = code_mower_gemini_cli.parse_response_json(response)
            if parsed is not None:
                return parsed
    return code_mower_gemini_cli.parse_response_json(stdout)


def _extract_muse_result(stdout: str) -> dict[str, Any] | None:
    """Pull the adoption result out of ``muse exec --json`` JSONL events."""
    response_text, _meta = code_mower_muse_cli.muse_jsonl_response(stdout)
    if response_text:
        parsed = code_mower_gemini_cli.parse_response_json(response_text)
        if parsed is not None:
            return parsed
    return code_mower_gemini_cli.parse_response_json(stdout)


def _scan_json_objects(text: str) -> list[Mapping[str, Any]]:
    """Decode every balanced JSON object in *text*, tolerating chatty output.

    Scans for ``{`` and attempts ``raw_decode`` at each position. Prose,
    progress lines, and unrelated JSON are skipped; nested objects are decoded
    at their own ``{`` so an embedded result object is still found. A ``{`` that
    appears inside a JSON string value cannot decode (its keys are escaped), so
    serialized-JSON string fields never produce phantom objects. Provider output
    is transient parsing input only and is never persisted.
    """
    decoder = json.JSONDecoder()
    objects: list[Mapping[str, Any]] = []
    index = 0
    while True:
        brace = text.find("{", index)
        if brace < 0:
            break
        # Advance one char past this ``{`` so a nested object is decoded at its
        # own position rather than being skipped inside an outer decode.
        index = brace + 1
        try:
            payload, _end = decoder.raw_decode(text[brace:])
        except json.JSONDecodeError:
            continue
        if isinstance(payload, Mapping):
            objects.append(payload)
    return objects


def _extract_devin_result(stdout: str) -> dict[str, Any] | None:
    """Pull the adoption result out of ``devin --print`` output.

    ``devin --print`` may stream tool and progress JSON to stdout before the
    final response, so first-brace/last-brace slicing cannot isolate the result.
    Every balanced JSON object in the output is decoded instead, and exactly one
    must be a mapping whose ``schema`` is ``code_mower.adoptionResult.v1``.
    Zero or multiple adoption-result candidates fail closed.
    """
    candidates = [
        dict(obj)
        for obj in _scan_json_objects(stdout)
        if obj.get("schema") == ADOPTION_RESULT_SCHEMA
    ]
    if len(candidates) != 1:
        return None
    return candidates[0]


def check_structured_result_capability(provider: str) -> bool:
    """Validate structured-result extraction and schema compliance using an offline fixture.

    Uses a zero-network, zero-token in-memory fixture to verify that Code Mower
    can correctly parse and validate adoption results from this provider.
    """
    from datetime import datetime, timedelta, timezone
    from code_mower.release_qualify import validate_adoption_result_payload

    canonical = provider.lower().replace("-", "_")
    recent = datetime.now(timezone.utc) - timedelta(seconds=60)
    sample_payload = {
        "schema": "code_mower.adoptionResult.v1",
        "timestamp_utc": recent.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "release_tag": "v1.0.8",
        "package_identity": "code-mower",
        "normalized_version": "1.0.8",
        "qualification_context": "cold_install",
        "starting_version": "",
        "ending_version": "1.0.8",
        "provider": canonical,
        "executor": canonical,
        "host_class": "local",
        "runtime_class": "python_3.12",
        "execution_state": "executed",
        "elapsed_seconds": 1.0,
        "outcome": "pass",
        "steps": [
            {
                "id": "doctor",
                "status": "pass",
                "elapsed_seconds": 1.0,
                "warning_count": 0,
                "owner_action_count": 0,
            }
        ],
    }
    payload_str = json.dumps(sample_payload)
    try:
        if canonical in {"claude_audit", "claude"}:
            claude_envelope = json.dumps({"is_error": False, "result": payload_str})
            extracted = _extract_claude_result(claude_envelope)
        elif canonical in {"antigravity", "antigravity_cli"}:
            extracted = _extract_antigravity_result(payload_str)
        elif canonical in {"muse", "muse_cli"}:
            muse_event = json.dumps({"payload_type": "run.output.delta", "payload": {"text": payload_str}})
            extracted = _extract_muse_result(muse_event)
        elif canonical in {"devin", "devin_cli"}:
            extracted = _extract_devin_result(payload_str)
        else:
            extracted = code_mower_gemini_cli.parse_response_json(payload_str)
        if not isinstance(extracted, Mapping):
            return False
        validate_adoption_result_payload(extracted)
        return True
    except Exception:
        return False


def check_antigravity_readiness(
    agy_bin: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    timeout_seconds: int = 10,
    child_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Detect whether installed agy CLI supports --new-project for campaign isolation.

    Fails closed with bounded actionable metadata (never leaking stdout/stderr,
    prompts, paths, auth details, or secrets) when the installed agy lacks the flag.
    """
    if not agy_bin:
        return {
            "ready": False,
            "provider": "antigravity",
            "capability": "new_project",
            "required_flag": "--new-project",
            "error": "command_not_found",
            "actionable": True,
            "message": "antigravity CLI is not installed",
            "remediation": "Install agy CLI on PATH or specify the executable in code-mower.yml.",
        }

    probe_env = dict(child_env) if child_env is not None else build_adapter_child_env("antigravity")
    probe_error = ""
    try:
        if runner is not None:
            try:
                completed = runner(
                    [agy_bin, "--help"],
                    timeout=timeout_seconds,
                    env=probe_env,
                )
            except TypeError:
                completed = runner([agy_bin, "--help"])
        else:
            completed = subprocess.run(
                [agy_bin, "--help"],
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout_seconds,
                env=probe_env,
            )
        output = (completed.stdout or "") + (completed.stderr or "")
        if completed.returncode != 0:
            probe_error = "capability_probe_failed"
        has_new_project = not probe_error and ("--new-project" in output.split())
    except subprocess.TimeoutExpired:
        probe_error = "capability_probe_timeout"
        has_new_project = False
    except OSError:
        probe_error = "capability_probe_failed"
        has_new_project = False

    if probe_error:
        timed_out = probe_error == "capability_probe_timeout"
        return {
            "ready": False,
            "provider": "antigravity",
            "capability": "new_project",
            "required_flag": "--new-project",
            "error": probe_error,
            "actionable": True,
            "message": (
                "antigravity CLI capability probe timed out"
                if timed_out
                else "antigravity CLI capability probe failed"
            ),
            "remediation": (
                "Retry the bounded agy --help probe; if it continues to time out, "
                "repair the CLI installation before running a campaign."
                if timed_out
                else "Verify that agy --help runs successfully, then retry campaign readiness."
            ),
        }

    if not has_new_project:
        return {
            "ready": False,
            "provider": "antigravity",
            "capability": "new_project",
            "required_flag": "--new-project",
            "error": "missing_new_project_capability",
            "actionable": True,
            "message": "installed agy CLI lacks required --new-project flag for campaign isolation",
            "remediation": "Upgrade agy CLI to a version whose --help exposes --new-project.",
        }

    return {
        "ready": True,
        "provider": "antigravity",
        "capability": "new_project",
        "required_flag": "--new-project",
        "error": "",
        "actionable": False,
        "message": "agy CLI supports --new-project campaign isolation",
        "remediation": "",
    }


def check_antigravity_new_project_capability(
    agy_bin: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    timeout_seconds: int = 10,
) -> bool:
    """Return True if installed agy supports --new-project, False otherwise."""
    return bool(
        check_antigravity_readiness(
            agy_bin,
            runner=runner,
            timeout_seconds=timeout_seconds,
        ).get("ready")
    )


def _strip_null_optional_step_fields(candidate: Any) -> None:
    """Normalize provider-omitted optional fields encoded as JSON ``null``.

    The Codex structured-output schema declares ``failure_reason`` as a
    required nullable field, so a missing value arrives as ``null``. The
    authoritative local schema treats the field as optional and non-nullable;
    strip ``null`` before validation so the two representations line up.
    """
    if not isinstance(candidate, dict):
        return
    steps = candidate.get("steps")
    if not isinstance(steps, list):
        return
    for step in steps:
        if isinstance(step, dict) and step.get("failure_reason") is None:
            step.pop("failure_reason", None)


def validate_bound_result(
    candidate: Any,
    *,
    provider: str,
    release_tag: str,
    package_identity: str,
    qualification_context: str,
    starting_version: str,
    target_runtime: str = "",
) -> dict[str, Any]:
    """Closed-validate a transient candidate and bind it to this campaign.

    Raises ``ValueError`` with a bounded message (never provider output) when
    the candidate is not a schema-valid adoption result for exactly this
    provider, release tag, package, context, and starting version.
    """
    if not isinstance(candidate, dict):
        raise ValueError("provider did not emit a JSON result object")
    if provider == "codex":
        _strip_null_optional_step_fields(candidate)
    validate_adoption_result_payload(candidate, expected_package_identity=package_identity)
    if candidate.get("provider") != provider:
        raise ValueError("provider result identity mismatch")
    if candidate.get("executor") != provider:
        raise ValueError("provider result identity mismatch")
    if candidate.get("release_tag") != release_tag:
        raise ValueError("provider result identity mismatch")
    if candidate.get("qualification_context") != qualification_context:
        raise ValueError("provider result identity mismatch")
    if str(candidate.get("starting_version") or "") != starting_version:
        raise ValueError("provider result identity mismatch")
    if target_runtime and candidate.get("runtime_class") != target_runtime:
        raise ValueError("provider result identity mismatch")
    return candidate


def _write_result_atomically(output_path: Path, result: Mapping[str, Any]) -> None:
    """Publish the validated result with a single atomic rename."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=str(output_path.parent),
        prefix=".tmp.",
        suffix=".json",
        delete=False,
    ) as handle:
        json.dump(dict(result), handle, indent=2, sort_keys=True)
        handle.write("\n")
        staging = Path(handle.name)
    os.replace(staging, output_path)


#: ``(argv, prompt_input, timeout, workdir, child_env) -> CompletedProcess``.
#: Never uses a shell; stdout/stderr are returned for transient parsing only.
ProviderRunner = Callable[
    [Sequence[str], str | None, int, Path, Mapping[str, str]],
    "subprocess.CompletedProcess[str]",
]


def run_provider_command(
    argv: Sequence[str],
    prompt_input: str | None,
    timeout_seconds: int,
    workdir: Path,
    child_env: Mapping[str, str],
) -> subprocess.CompletedProcess[str]:
    """Default argv-only provider runner with an explicit minimal environment."""
    return subprocess.run(
        list(argv),
        input=prompt_input,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout_seconds,
        cwd=str(workdir),
        env=dict(child_env),
    )


def _default_codex_campaign_home(env: Mapping[str, str] | None = None) -> Path:
    current_env = os.environ if env is None else env
    configured = str(current_env.get(CODEX_CAMPAIGN_HOME_ENV, "") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".config" / "code-mower" / "provider-homes" / "codex"


#: Bounded, non-secret words describing whether the selected isolated
#: credential source exists. Never a path, an account, or credential content.
CODEX_AUTH_SOURCE_PRESENT = "present"
CODEX_AUTH_SOURCE_MISSING = "missing"
CODEX_AUTH_SOURCE_UNUSABLE = "unusable"
CODEX_AUTH_SOURCE_EXTERNAL = "external"


def _enforce_campaign_auth_file(home: Path) -> None:
    """Reject anything but a private regular credential file, then tighten it.

    File mode is the one supported source that leaves a credential on disk, so
    the containing home stays ``0700`` and the credential itself is forced to
    ``0600``. A symlink is refused outright: it would let a credential Code
    Mower does not control decide what the isolated home reads.
    """
    auth_path = home / CODEX_CAMPAIGN_AUTH_FILENAME
    if auth_path.is_symlink():
        raise ValueError("isolated Codex campaign credential is a symlink")
    if not auth_path.exists():
        return
    if not auth_path.is_file():
        raise ValueError("isolated Codex campaign credential is not a regular file")
    auth_path.chmod(0o600)


def codex_campaign_auth_source_state(
    home: Path,
    auth_mode: str = DEFAULT_CODEX_AUTH_MODE,
) -> str:
    """Return the bounded state of one home's selected credential source.

    Keyring mode reports :data:`CODEX_AUTH_SOURCE_EXTERNAL`: the credential
    lives in the OS keyring, which Code Mower deliberately never reads. File
    mode reports only whether the maintained CLI's credential file exists and
    is usable -- never its contents, its size, or its path.
    """
    if auth_mode != CODEX_AUTH_MODE_FILE:
        return CODEX_AUTH_SOURCE_EXTERNAL
    auth_path = home / CODEX_CAMPAIGN_AUTH_FILENAME
    try:
        if auth_path.is_symlink() or (auth_path.exists() and not auth_path.is_file()):
            return CODEX_AUTH_SOURCE_UNUSABLE
        return CODEX_AUTH_SOURCE_PRESENT if auth_path.is_file() else CODEX_AUTH_SOURCE_MISSING
    except OSError:
        return CODEX_AUTH_SOURCE_UNUSABLE


def prepare_codex_campaign_home(
    codex_home: Path | None = None,
    *,
    auth_mode: str | None = None,
) -> Path:
    """Create the non-secret isolated home used by campaign Codex runs.

    ``auth_mode`` defaults to the explicit selection in the environment, which
    is itself keyring mode unless the operator opted in. Keyring mode is
    unchanged: a credential file in the home means the home is not the
    keyring-only boundary it claims to be, so it is refused. File mode is the
    opt-in headless path and accepts exactly one credential file, under Code
    Mower's own permissions.
    """
    mode = resolve_codex_campaign_auth_mode() if auth_mode is None else auth_mode
    config = build_codex_campaign_config(mode)
    home = (codex_home or _default_codex_campaign_home()).expanduser().resolve()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        home.chmod(0o700)
    except OSError:
        pass
    if mode == CODEX_AUTH_MODE_FILE:
        _enforce_campaign_auth_file(home)
    elif (home / CODEX_CAMPAIGN_AUTH_FILENAME).exists():
        raise ValueError("isolated Codex home contains readable file credentials")
    config_path = home / "config.toml"
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=str(home),
        prefix=".config.",
        suffix=".toml",
        delete=False,
    ) as handle:
        handle.write(config)
        staging = Path(handle.name)
    staging.chmod(0o600)
    os.replace(staging, config_path)
    return home


def build_adapter_child_env(
    provider: str,
    *,
    codex_home: Path | None = None,
    codex_auth_mode: str = DEFAULT_CODEX_AUTH_MODE,
) -> dict[str, str]:
    """Return the minimal ambient environment required by one provider CLI.

    Provider API keys, GitHub tokens, Code Mower cloud tokens, and unrelated
    shell state never reach the child. Claude, Antigravity, and Muse retain the
    ambient home only for their existing login stores. Codex retains only the
    OS HOME needed to locate the platform keyring while CODEX_HOME points at
    Code Mower's isolated config and state directory. Muse's explicit key uses
    stdin.

    A file-mode Codex home reads its credential from ``CODEX_HOME`` and never
    consults a keyring, so the Secret Service session coordinates are dropped
    from the child as well.
    """
    allowlist = list(ADAPTER_ENV_ALLOWLIST)
    if provider == "codex" and codex_auth_mode == CODEX_AUTH_MODE_FILE:
        allowlist = [name for name in allowlist if name not in KEYRING_SESSION_ENV_NAMES]
    child_env = build_allowlisted_child_env(
        allowlist,
        preserve_ambient_home=True,
        ambient_home_keys=("HOME",) if provider == "codex" else DEFAULT_HOME_ENV_KEYS,
    )
    if provider == "codex":
        home = (codex_home or _default_codex_campaign_home()).expanduser().resolve()
        child_env["CODEX_HOME"] = str(home)
    return child_env


def _fail(provider: str, reason: str) -> int:
    """Report a bounded adapter failure. Never echoes provider output or paths."""
    print(f"error: {provider} campaign adapter: {reason}", file=sys.stderr)
    return 1


def _resolve_provider_bin(provider: str, provider_bin: str) -> str | None:
    """Resolve the provider CLI without executing it."""
    if not provider_bin:
        return None
    located = shutil.which(provider_bin)
    if located:
        return located
    candidate = Path(provider_bin).expanduser()
    if candidate.is_file():
        return str(candidate)
    return None


def _check_campaign_identity(
    *,
    release_tag: str,
    package_spec: str,
    qualification_context: str,
    starting_version: str,
    package_source: str = DEFAULT_PACKAGE_SOURCE,
) -> tuple[str, str]:
    """Return (package_identity, normalized_version) or raise ValueError."""
    valid, normalized_version, tag_error = _validate_tag_format(release_tag)
    if not valid:
        raise ValueError(f"invalid release tag: {tag_error}")
    package_identity, spec_version = _parse_exact_package_spec(package_spec)
    if spec_version != normalized_version:
        raise ValueError("release tag and package spec versions disagree")
    _validate_qualification_context(qualification_context)
    _validate_starting_version(starting_version)
    _validate_package_source(package_source)
    if qualification_context == "upgrade":
        if not starting_version:
            raise ValueError("upgrade qualification requires starting_version")
        if _version_key(starting_version) >= _version_key(normalized_version):
            raise ValueError("starting_version must be lower than the release version")
    elif starting_version:
        raise ValueError("starting_version is only valid for upgrade qualification")
    return package_identity, normalized_version


def run_campaign_adapter(
    *,
    provider: str,
    provider_bin: str,
    release_tag: str,
    package_spec: str,
    qualification_context: str,
    starting_version: str,
    output_path: Path,
    timeout_seconds: int = DEFAULT_PROVIDER_TIMEOUT_SECONDS,
    model: str = "",
    claude_max_budget_usd: str = "",
    muse_max_model_steps: int = MUSE_DEFAULT_MAX_MODEL_STEPS,
    muse_reasoning_effort: str = "",
    codex_home: Path | None = None,
    package_source: str = DEFAULT_PACKAGE_SOURCE,
    python_bin: str = "",
    target_runtime: str = "",
    provider_runner: ProviderRunner = run_provider_command,
    capability_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> int:
    """Run one maintained provider adapter. Returns a process exit code.

    Exit 0 if and only if the provider CLI ran and a validated, bound
    adoption result was written to ``output_path``. Every other outcome exits
    non-zero with a bounded stderr message and writes nothing: raw provider
    output is diagnostic-only and transient.
    """
    if provider not in SUPPORTED_ADAPTER_PROVIDERS:
        return _fail(provider, "unsupported campaign adapter provider")
    if timeout_seconds <= 0:
        return _fail(provider, "timeout must be a positive number of seconds")

    try:
        output_path.unlink(missing_ok=True)
    except OSError:
        return _fail(provider, "could not clear the prior result file")

    resolved_bin = _resolve_provider_bin(provider, provider_bin)
    if resolved_bin is None:
        return _fail(provider, "provider CLI is not installed")

    try:
        package_identity, normalized_version = _check_campaign_identity(
            release_tag=release_tag,
            package_spec=package_spec,
            qualification_context=qualification_context,
            starting_version=starting_version,
            package_source=package_source,
        )
    except ValueError as exc:
        return _fail(provider, str(exc)[:180])

    prompt = build_qualification_prompt(
        provider=provider,
        release_tag=release_tag,
        package_spec=package_spec,
        package_identity=package_identity,
        normalized_version=normalized_version,
        qualification_context=qualification_context,
        starting_version=starting_version,
        package_source=package_source,
        python_bin=python_bin,
        target_runtime=target_runtime,
    )
    prepared_codex_home: Path | None = None
    if provider == "codex":
        # The adapter applies the same readiness rule doctor reports: an
        # unsupported selection fails closed here rather than silently falling
        # back to an ambient home or an ambient token.
        try:
            codex_auth_mode = resolve_codex_campaign_auth_mode()
        except ValueError as exc:
            return _fail(provider, str(exc)[:180])
        try:
            prepared_codex_home = prepare_codex_campaign_home(
                codex_home, auth_mode=codex_auth_mode
            )
        except (OSError, ValueError):
            return _fail(
                provider,
                f"isolated {codex_auth_mode}-backed auth home is not usable",
            )
        if (
            codex_campaign_auth_source_state(prepared_codex_home, codex_auth_mode)
            == CODEX_AUTH_SOURCE_MISSING
        ):
            return _fail(
                provider,
                "isolated campaign home holds no file-mode credential; run the "
                "documented login for it first",
            )
    child_env = build_adapter_child_env(
        provider,
        codex_home=prepared_codex_home,
        codex_auth_mode=codex_auth_mode if provider == "codex" else DEFAULT_CODEX_AUTH_MODE,
    )

    muse_api_key = ""
    if provider == "antigravity" and not _env_flag_enabled(ANTIGRAVITY_AMBIENT_HOME_ENV):
        return _fail(
            provider,
            f"local OAuth requires {ANTIGRAVITY_AMBIENT_HOME_ENV}=1 in a trusted environment",
        )
    if provider == "muse":
        muse_api_key = code_mower_muse_cli.resolve_muse_api_key()
        if not muse_api_key and not _env_flag_enabled(MUSE_AMBIENT_HOME_ENV):
            return _fail(
                provider,
                f"provider auth requires META_API_KEY or {MUSE_AMBIENT_HOME_ENV}=1",
            )
        if not muse_reasoning_effort:
            muse_reasoning_effort = _first_env_value(MUSE_REASONING_ENV_NAMES)

    try:
        with tempfile.TemporaryDirectory(prefix="code-mower-campaign-") as temp_name:
            workdir = Path(temp_name)
            workspace_dir = workdir / "workspace"
            workspace_dir.mkdir()
            if provider == "codex":
                schema_path = workdir / "adoption-result.schema.json"
                schema_path.write_text(
                    json.dumps(build_codex_response_format_schema(), indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                last_message_path = workdir / "last-message.md"
                codex_model = model or _first_env_value(CODEX_MODEL_ENV_NAMES)
                argv = build_codex_argv(
                    codex_bin=resolved_bin,
                    schema_path=str(schema_path),
                    last_message_path=str(last_message_path),
                    workdir=str(workdir),
                    model=codex_model,
                )
                completed = provider_runner(argv, prompt, timeout_seconds, workdir, child_env)
                if completed.returncode != 0:
                    return _fail(
                        provider,
                        f"provider CLI exited {completed.returncode}",
                    )
                try:
                    last_message = last_message_path.read_text(encoding="utf-8")
                except OSError:
                    return _fail(provider, "provider CLI wrote no result message")
                candidate: Any = code_mower_gemini_cli.parse_response_json(last_message)
            elif provider == "claude":
                claude_model = model or os.environ.get(CLAUDE_MODEL_ENV_NAME, "").strip()
                claude_model = claude_model or CLAUDE_DEFAULT_MODEL
                budget = (
                    claude_max_budget_usd.strip()
                    or os.environ.get(CLAUDE_BUDGET_ENV_NAME, "").strip()
                    or CLAUDE_DEFAULT_MAX_BUDGET_USD
                )
                argv = build_claude_argv(
                    claude_bin=resolved_bin,
                    model=claude_model,
                    max_budget_usd=budget,
                    schema_json=json.dumps(ADOPTION_RESULT_JSON_SCHEMA, separators=(",", ":")),
                    workspace_dir=str(workdir),
                    package_source=package_source,
                )
                completed = provider_runner(argv, prompt, timeout_seconds, workdir, child_env)
                if completed.returncode != 0:
                    return _fail(
                        provider,
                        f"provider CLI exited {completed.returncode}",
                    )
                candidate = _extract_claude_result(completed.stdout)
            elif provider == "antigravity":
                readiness = check_antigravity_readiness(
                    resolved_bin,
                    runner=capability_runner,
                    child_env=child_env,
                )
                if not readiness["ready"]:
                    return _fail(provider, readiness["message"])
                prompt_path = workspace_dir / "campaign.prompt-input.txt"
                prompt_path.write_text(prompt, encoding="utf-8")
                agy_model = (
                    model
                    or _first_env_value(ANTIGRAVITY_MODEL_ENV_NAMES)
                    or code_mower_antigravity_cli.DEFAULT_ANTIGRAVITY_MODEL
                )
                argv = build_antigravity_argv(
                    agy_bin=resolved_bin,
                    workspace_dir=str(workspace_dir),
                    prompt_file=str(prompt_path),
                    timeout_seconds=timeout_seconds,
                    model=agy_model,
                )
                completed = provider_runner(argv, None, timeout_seconds, workspace_dir, child_env)
                if completed.returncode != 0:
                    return _fail(
                        provider,
                        f"provider CLI exited {completed.returncode}",
                    )
                candidate = _extract_antigravity_result(completed.stdout)
            elif provider == "devin_cli":
                prompt_path = workspace_dir / "campaign.prompt-input.txt"
                prompt_path.write_text(prompt, encoding="utf-8")
                prompt_path.chmod(0o600)
                devin_model = model or _first_env_value(DEVIN_MODEL_ENV_NAMES)
                argv = build_devin_argv(
                    devin_bin=resolved_bin,
                    prompt_file=prompt_path.name,
                    model=devin_model,
                )
                completed = provider_runner(
                    argv, None, timeout_seconds, workspace_dir, child_env
                )
                if completed.returncode != 0:
                    return _fail(
                        provider,
                        f"provider CLI exited {completed.returncode}",
                    )
                candidate = _extract_devin_result(completed.stdout)
            else:  # provider == "muse"
                prompt_path = workspace_dir / "campaign.prompt-input.txt"
                prompt_path.write_text(prompt, encoding="utf-8")
                muse_model = model or _first_env_value(MUSE_MODEL_ENV_NAMES)
                argv = build_muse_argv(
                    muse_bin=resolved_bin,
                    prompt_file=str(prompt_path),
                    workspace_dir=str(workspace_dir),
                    max_model_steps=muse_max_model_steps,
                    model=muse_model,
                    reasoning_effort=muse_reasoning_effort,
                    api_key_via_stdin=bool(muse_api_key),
                )
                # The API key travels only on stdin to the provider CLI; it is
                # never written to disk, the prompt, or campaign state.
                stdin_text: str | None = muse_api_key if muse_api_key else None
                completed = provider_runner(
                    argv, stdin_text, timeout_seconds, workspace_dir, child_env
                )
                if completed.returncode != 0:
                    return _fail(
                        provider,
                        f"provider CLI exited {completed.returncode}",
                    )
                candidate = _extract_muse_result(completed.stdout)
    except subprocess.TimeoutExpired:
        return _fail(provider, f"provider CLI exceeded {timeout_seconds}s")
    except OSError:
        return _fail(provider, "provider CLI is not installed")

    try:
        result = validate_bound_result(
            candidate,
            provider=provider,
            release_tag=release_tag,
            package_identity=package_identity,
            qualification_context=qualification_context,
            starting_version=starting_version,
            target_runtime=target_runtime,
        )
    except ValueError as exc:
        return _fail(provider, str(exc)[:180])

    try:
        _write_result_atomically(output_path, result)
    except OSError:
        return _fail(provider, "could not write the validated result file")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Maintained release-campaign adapter: invoke one provider CLI to "
            "qualify a release and write a validated adoption result."
        )
    )
    parser.add_argument("--provider", required=True, choices=SUPPORTED_ADAPTER_PROVIDERS)
    parser.add_argument("--provider-bin", required=True)
    parser.add_argument("--python-bin", default="")
    parser.add_argument("--target-runtime", default="")
    parser.add_argument("--release-tag", required=True)
    parser.add_argument("--package-spec", required=True)
    parser.add_argument("--qualification-context", required=True)
    parser.add_argument("--starting-version", default="")
    parser.add_argument("--package-source", default=DEFAULT_PACKAGE_SOURCE)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--timeout-seconds", type=int, default=DEFAULT_PROVIDER_TIMEOUT_SECONDS)
    parser.add_argument("--model", default="")
    parser.add_argument("--claude-max-budget-usd", default="")
    parser.add_argument("--muse-max-model-steps", type=int, default=MUSE_DEFAULT_MAX_MODEL_STEPS)
    parser.add_argument("--muse-reasoning-effort", default="")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.timeout_seconds <= 0:
        parser.error("timeout-seconds must be a positive number of seconds")
    if args.muse_max_model_steps <= 0:
        parser.error("muse-max-model-steps must be a positive number of steps")
    return run_campaign_adapter(
        provider=args.provider,
        provider_bin=args.provider_bin,
        release_tag=args.release_tag,
        package_spec=args.package_spec,
        qualification_context=args.qualification_context,
        starting_version=args.starting_version,
        package_source=args.package_source,
        output_path=args.output,
        timeout_seconds=args.timeout_seconds,
        model=args.model,
        claude_max_budget_usd=args.claude_max_budget_usd,
        muse_max_model_steps=args.muse_max_model_steps,
        muse_reasoning_effort=args.muse_reasoning_effort,
        python_bin=args.python_bin,
        target_runtime=args.target_runtime,
    )


if __name__ == "__main__":
    raise SystemExit(main())
