"""Claude CLI environment cleanup helpers."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path


CLAUDE_AUTH_OVERRIDE_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_API_KEY",
    "CLAUDE_CONFIG_DIR",
)

# The bounce command deliberately tests whether a stored Claude Code setup
# token is shadowing otherwise healthy interactive credentials. Audit wrappers
# must keep this token because it is the supported durable service credential.
CLAUDE_BOUNCE_AUTH_OVERRIDE_ENV = (
    *CLAUDE_AUTH_OVERRIDE_ENV,
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT",
)

GITHUB_TOKEN_ENV = ("GITHUB_TOKEN", "GH_TOKEN")

_TRUTHY = {"1", "true", "yes", "on"}


def env_flag(value: str | None) -> bool:
    return (value or "").strip().lower() in _TRUTHY


def clean_claude_cli_env(
    base_env: Mapping[str, str],
    *,
    unset_github_tokens: bool = False,
    scrub_auth_overrides: bool = True,
    extra_unset: tuple[str, ...] = (),
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Return a Claude CLI child environment with known stale overrides removed."""

    env = dict(base_env)
    names: list[str] = []
    if unset_github_tokens:
        from code_mower.provider_runners.github_auth import provider_unset_env_names
        names.extend(provider_unset_env_names(base_env))
    if scrub_auth_overrides:
        names.extend(CLAUDE_AUTH_OVERRIDE_ENV)
    names.extend(extra_unset)

    removed: list[str] = []
    for name in dict.fromkeys(name for name in names if name):
        if name in env:
            removed.append(name)
            env.pop(name, None)
    return env, tuple(removed)


def isolated_claude_cli_env(
    base_dir: Path,
    base_env: Mapping[str, str] | None = None,
    *,
    source_home: Path | None = None,
    auth_relpaths: Sequence[str] | None = None,
    unset_github_tokens: bool = True,
    scrub_auth_overrides: bool = True,
    extra_unset: tuple[str, ...] = (),
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Return a clean Claude CLI child env with an isolated ephemeral HOME/TMPDIR."""
    from code_mower.provider_runners.process import prepare_ephemeral_audit_home

    resolved = os.environ if base_env is None else base_env
    if not scrub_auth_overrides and resolved.get("CLAUDE_CONFIG_DIR", "").strip():
        raise ValueError("Cannot preserve CLAUDE_CONFIG_DIR with isolated Claude HOME; unset CLAUDE_CONFIG_DIR or disable CODE_MOWER_EPHEMERAL_RUNNER_HOME")
    env, removed = clean_claude_cli_env(resolved, unset_github_tokens=unset_github_tokens, scrub_auth_overrides=scrub_auth_overrides, extra_unset=("CLAUDE_CONFIG_DIR", *extra_unset))
    has_override = not scrub_auth_overrides and any(env.get(k, "").strip() for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_API_KEY"))
    effective_relpaths = () if (has_override and auth_relpaths is None) else auth_relpaths
    raw_home = resolved.get("HOME", "").strip() or resolved.get("USERPROFILE", "").strip()
    src = source_home if source_home is not None else (Path(raw_home) if raw_home else None)
    env.update(prepare_ephemeral_audit_home(base_dir, provider="claude", source_home=src, auth_relpaths=effective_relpaths))
    return env, removed


def render_claude_env_unset_snippet(
    *,
    include_comments: bool = True,
    names: tuple[str, ...] = CLAUDE_AUTH_OVERRIDE_ENV,
) -> str:
    lines: list[str] = []
    if include_comments:
        lines.extend(
            [
                "# Source this file to remove Claude/Anthropic auth overrides",
                "# from the current shell before running Claude Code.",
                "# It does not delete Claude credentials or modify your keychain.",
            ]
        )
    lines.extend(f"unset {name}" for name in names)
    return "\n".join(lines) + "\n"


__all__ = (
    "CLAUDE_AUTH_OVERRIDE_ENV",
    "CLAUDE_BOUNCE_AUTH_OVERRIDE_ENV",
    "GITHUB_TOKEN_ENV",
    "clean_claude_cli_env",
    "env_flag",
    "isolated_claude_cli_env",
    "render_claude_env_unset_snippet",
)
