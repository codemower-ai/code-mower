"""Provider template catalog and starter configuration path helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from .config import ConfigError, load_config


DEFAULT_PROVIDER_TEMPLATES = "code-mower.provider-templates.yml"
PACKAGED_STARTER_CONFIG_NAME = "code-mower.example.yml"


def _as_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    raise ConfigError(f"{name} must be a mapping")


def load_provider_templates(path: Path) -> Mapping[str, Any]:
    templates = load_config(path)
    if templates.get("version") not in {1, "1"}:
        raise ConfigError("provider templates version must be 1")
    _as_mapping(templates.get("provider_templates"), "provider_templates")
    profiles = _as_mapping(templates.get("profiles"), "profiles")
    for profile_id, profile in profiles.items():
        if not isinstance(profile, Mapping):
            raise ConfigError(
                f"provider template profile {profile_id!r} must be a mapping"
            )
    return templates


def resolve_provider_templates_path(path_text: str) -> Path:
    path = Path(path_text)
    if path_text != DEFAULT_PROVIDER_TEMPLATES or path.is_absolute():
        return path

    module_dir = Path(__file__).resolve().parent
    candidates = (
        module_dir.parent / DEFAULT_PROVIDER_TEMPLATES,
        module_dir / "templates" / "providers.yml",
        Path.cwd() / DEFAULT_PROVIDER_TEMPLATES,
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


def packaged_starter_config_path() -> Path:
    """Return the maintained packaged starter configuration."""
    module_dir = Path(__file__).resolve().parent
    candidates = (
        module_dir / "templates" / PACKAGED_STARTER_CONFIG_NAME,
        module_dir.parents[1] / PACKAGED_STARTER_CONFIG_NAME,
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise ConfigError(
        "packaged starter configuration is missing from this installation; "
        "reinstall code-mower or pass an explicit config path"
    )
