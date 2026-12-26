"""Trusted runtime-probe inputs for doctor lane checks.

Lane config is read from the checkout, which a pull request author controls, so
runtime probes never execute repository-supplied commands or arguments and never
send credentials to repository-supplied endpoints. Probes use built-in CLI specs,
operator environment overrides, packaged or loopback API endpoints, and an
allowlisted environment.
"""

from __future__ import annotations

import dataclasses
import functools
import ipaddress
import os
import shutil
import urllib.parse
from pathlib import Path
from typing import AbstractSet, Any, Callable, Mapping, Sequence

from code_mower.package_paths import load_provider_templates
from .common import local_llm_profiles

_TRUSTED_CLI_SPECS: Mapping[str, Mapping[str, Any]] = {
    "codex": {"provider": "codex", "driver": "local_cli", "provider_config": {"command": "codex", "command_env": "CODEX_CLI_PATH", "doctor_probe_args": ["--version"]}},
    "claude": {"provider": "claude", "driver": "local_cli", "provider_config": {"command": "claude", "command_env": "CLAUDE_CLI_PATH", "doctor_probe_args": ["--version"]}},
    "antigravity": {"provider": "antigravity", "driver": "local_cli", "provider_config": {"command": "agy", "alternate_commands": ["antigravity"], "command_env": "ANTIGRAVITY_CLI_COMMAND", "doctor_probe_args": ["--version"]}},
}
_CLI_ENV_VARS: Mapping[str, tuple[str, ...]] = {"codex": ("CODEX_CLI_PATH",), "claude": ("CLAUDE_CLI_PATH",), "antigravity": ("ANTIGRAVITY_CLI_COMMAND", "ANTIGRAVITY_CLI_PATH")}
PROBE_ENV_ALLOWLIST = frozenset({"PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR", "TMP", "TEMP", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
                                 "SYSTEMROOT", "COMSPEC", "PATHEXT", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "CODEX_HOME", "CLAUDE_CONFIG_DIR"})
TRUSTED_API_BASE_ENV = "LOCAL_LLM_API_BASE"
TRUSTED_API_KEY_ENV_NAMES = frozenset({"LOCAL_LLM_API_KEY"})
TRUSTED_MODEL_ENV_NAMES = ("LOCAL_LLM_MODEL", "CODE_MOWER_LOCAL_LLM_MODEL")
_PACKAGED_DISCOVERY_KEYS = ("command", "alternate_commands", "command_env", "local_cli_path_basename_only")


def _expand_override_path(override: str, env: Mapping[str, str]) -> str:
    if (override == "~" or override.startswith(("~/", "~\\"))) and (home := env.get("HOME", "").strip()):
        return home if override == "~" else os.path.join(home, override[2:].lstrip("/\\"))
    return os.path.expanduser(override)


def trusted_cli_spec(
    spec_id: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> Mapping[str, Any] | None:
    base = _TRUSTED_CLI_SPECS.get(spec_id)
    if base is None:
        return None
    env = os.environ if environ is None else environ
    cfg = dict(base["provider_config"])
    for env_name in _CLI_ENV_VARS.get(spec_id, ()):
        if override := env.get(env_name, "").strip():
            expanded = _expand_override_path(override, env)
            unexpanded = expanded.startswith("~")
            return {**base, "provider": "" if unexpanded else base["provider"], "provider_config": {"command": "" if unexpanded else expanded, "doctor_probe_args": cfg["doctor_probe_args"]}}
    return {**base, "provider_config": cfg}


@functools.lru_cache(maxsize=1)
def _packaged_cli_discovery() -> Mapping[str, Mapping[str, Any]]:
    path = Path(__file__).resolve().parent.parent / "templates" / "providers.yml"
    try:
        templates = load_provider_templates(path)
    except (OSError, ValueError):
        return {}
    configs: dict[str, Mapping[str, Any]] = {}
    for template in templates["provider_templates"].values():
        if not isinstance(template, Mapping) or template.get("driver") != "local_cli":
            continue
        provider = str(template.get("provider") or "")
        cfg = template.get("provider_config")
        if provider and provider not in configs and isinstance(cfg, Mapping) and (
            cfg.get("command") or cfg.get("command_env")
        ):
            configs[provider] = {key: cfg[key] for key in _PACKAGED_DISCOVERY_KEYS if key in cfg}
    return configs


def trusted_legacy_cli_lane(lane: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Return built-in lookup config for a legacy lane's provider, ignoring repo commands.

    Providers with a built-in probe spec get its `doctor_probe_args`; other packaged
    providers get PATH lookup only, so nothing is executed for them.
    """
    provider = str(lane.get("provider") or "")
    spec = trusted_cli_spec(provider)
    if spec is None and (cfg := _packaged_cli_discovery().get(provider)) is not None:
        spec = {"provider": provider, "driver": "local_cli", "provider_config": dict(cfg)}
    redact = isinstance(lc := lane.get("provider_config"), Mapping) and lc.get("local_cli_path_basename_only")
    return {**spec, "provider_config": {**spec["provider_config"], "local_cli_path_basename_only": True}} if spec and redact else spec


def _home_dir() -> Path | None:
    try:
        return Path.home().resolve()
    except RuntimeError:
        return None


def _is_broad_non_git_root(root: Path) -> bool:
    if (root / ".git").exists():
        return False
    home = _home_dir()
    return root == root.parent or (home is not None and root == home)


def _path_entry_is_local(entry: str, root: Path | None) -> bool:
    if root is None:
        return False
    resolved_root = root.resolve()
    real_entry = Path(os.path.realpath(entry))
    stripped = entry.rstrip(os.sep) or os.sep
    link_entry = Path(os.path.realpath(os.path.dirname(stripped) or ".")) / os.path.basename(stripped)
    if _is_broad_non_git_root(resolved_root):
        return real_entry == resolved_root or link_entry == resolved_root
    return (
        real_entry.is_relative_to(resolved_root)
        or link_entry.is_relative_to(resolved_root)
        or Path(os.path.normpath(entry)).is_relative_to(resolved_root)
    )


def minimal_probe_env(
    root: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    extra_allowlist: Sequence[str] | AbstractSet[str] = (),
) -> dict[str, str]:
    source = os.environ if environ is None else environ
    allowed = PROBE_ENV_ALLOWLIST | frozenset(extra_allowlist) if extra_allowlist else PROBE_ENV_ALLOWLIST
    env = {name: value for name, value in source.items() if name in allowed}
    raw_path = source["PATH"] if "PATH" in source else os.defpath
    paths = [p for p in raw_path.split(os.pathsep) if os.path.isabs(p) and not _path_entry_is_local(p, root)]
    env["PATH"] = os.pathsep.join(paths) if paths else os.devnull
    return env


def checkout_root(repo_root: Path | None = None) -> Path | None:
    start = (repo_root or Path.cwd()).resolve()
    git_root = next((p for p in (start, *start.parents) if (p / ".git").exists()), None)
    return git_root if git_root is not None else start


def checkout_local(resolved: str, root: Path | None) -> bool:
    if root is None:
        return False
    resolved_root = root.resolve()
    real_target = Path(os.path.realpath(resolved))
    real_dir = Path(os.path.realpath(os.path.dirname(resolved) or "."))
    if _is_broad_non_git_root(resolved_root):
        return real_target.parent == resolved_root or real_dir == resolved_root
    return real_target.is_relative_to(resolved_root) or real_dir.is_relative_to(resolved_root)


def which_trusted(candidate: str, *, path: str | None, root: Path | None, which: Callable[..., str | None] = shutil.which) -> str | None:
    if root is None:
        return which(candidate, path=path)
    if os.path.dirname(candidate):
        resolved = which(candidate, path=path)
        return resolved if resolved and not checkout_local(resolved, root) else None
    raw_path = os.environ.get("PATH", os.defpath) if path is None else path
    for entry in raw_path.split(os.pathsep):
        if entry and (resolved := which(candidate, path=entry)) and not checkout_local(resolved, root):
            return resolved
    return None


def _http_host(url: str) -> str | None:
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        _ = parts.port
    except ValueError:
        return None
    clean = "@" not in parts.netloc and not (parts.query or parts.fragment)
    return host if parts.scheme in {"http", "https"} and host and clean else None


def _is_loopback_url(url: str) -> bool:
    host = _http_host(url)
    if host is None:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def trusted_api_base(repo_api_base: str) -> str | None:
    """Return the endpoint a probe may contact, or None when it is repo-chosen and remote."""
    if override := os.environ.get(TRUSTED_API_BASE_ENV, "").strip():
        return override if _http_host(override) else None
    packaged = {profile.api_base for profile in local_llm_profiles.LOCAL_LLM_PROFILES.values()}
    if repo_api_base in packaged or _is_loopback_url(repo_api_base):
        return repo_api_base
    return None


def trusted_runtime_profile(
    profile: local_llm_profiles.LocalLlmProfile,
) -> local_llm_profiles.LocalLlmProfile:
    """Apply only operator model overrides, never repo-named env vars."""
    for name in TRUSTED_MODEL_ENV_NAMES:
        if model := os.environ.get(name, "").strip():
            return dataclasses.replace(profile, model=model)
    return profile


def trusted_api_key(lane: Mapping[str, Any]) -> str:
    """Read the probe key only from allowlisted provider key env names."""
    provider_config = lane.get("provider_config", {})
    names: list[str] = []
    if isinstance(provider_config, Mapping) and provider_config.get("api_key_env"):
        names.append(str(provider_config["api_key_env"]))
    token_env = lane.get("token_env", [])
    if isinstance(token_env, (list, tuple)):
        names.extend(str(item) for item in token_env)
    for name in names:
        if name in TRUSTED_API_KEY_ENV_NAMES and (value := os.environ.get(name)):
            return value
    return "EMPTY"
