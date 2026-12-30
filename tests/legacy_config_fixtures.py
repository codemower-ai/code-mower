"""Shared in-memory/temp fixtures replacing checked-in root config & legacy workflows.

Decouples tests from reading root ``code-mower.yml`` or checked-in legacy
``.github/workflows/*.yml`` files directly off disk while preserving full
template rendering, config loading, and contract validation.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Mapping

from code_mower import config as cm_config

ROOT = Path(__file__).resolve().parents[1]
STARTER_CONFIG = ROOT / "src/code_mower/templates/code-mower.example.yml"


def _yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(str(value))


def _yaml_empty_container(value: Any) -> str | None:
    if isinstance(value, Mapping) and not value:
        return "{}"
    if isinstance(value, (list, tuple)) and not value:
        return "[]"
    return None


def _yaml_inline_sequence(value: Any) -> str | None:
    if not isinstance(value, (list, tuple)):
        return None
    if any(isinstance(item, (Mapping, list, tuple)) for item in value):
        return None
    return "[" + ", ".join(_yaml_scalar(item) for item in value) + "]"


def _render_yaml(value: Any, *, indent: int = 0) -> list[str]:
    prefix = " " * indent
    if isinstance(value, Mapping):
        lines: list[str] = []
        for key, item in value.items():
            empty_container = _yaml_empty_container(item)
            if empty_container is not None:
                lines.append(f"{prefix}{key}: {empty_container}")
            elif isinstance(item, (Mapping, list, tuple)):
                lines.append(f"{prefix}{key}:")
                lines.extend(_render_yaml(item, indent=indent + 2))
            else:
                lines.append(f"{prefix}{key}: {_yaml_scalar(item)}")
        return lines
    if isinstance(value, (list, tuple)):
        lines = []
        for item in value:
            empty_container = _yaml_empty_container(item)
            inline_sequence = _yaml_inline_sequence(item)
            if empty_container is not None:
                lines.append(f"{prefix}- {empty_container}")
            elif inline_sequence is not None:
                lines.append(f"{prefix}- {inline_sequence}")
            elif isinstance(item, Mapping):
                items = list(item.items())
                first_key, first_value = items[0]
                first_empty = _yaml_empty_container(first_value)
                if first_empty is not None:
                    lines.append(f"{prefix}- {first_key}: {first_empty}")
                elif isinstance(first_value, (Mapping, list, tuple)):
                    lines.append(f"{prefix}- {first_key}:")
                    lines.extend(_render_yaml(first_value, indent=indent + 4))
                else:
                    lines.append(f"{prefix}- {first_key}: {_yaml_scalar(first_value)}")
                for key, nested in items[1:]:
                    nested_empty = _yaml_empty_container(nested)
                    if nested_empty is not None:
                        lines.append(f"{' ' * (indent + 2)}{key}: {nested_empty}")
                    elif isinstance(nested, (Mapping, list, tuple)):
                        lines.append(f"{' ' * (indent + 2)}{key}:")
                        lines.extend(_render_yaml(nested, indent=indent + 4))
                    else:
                        lines.append(f"{' ' * (indent + 2)}{key}: {_yaml_scalar(nested)}")
            elif isinstance(item, (list, tuple)):
                lines.append(f"{prefix}-")
                lines.extend(_render_yaml(item, indent=indent + 2))
            else:
                lines.append(f"{prefix}- {_yaml_scalar(item)}")
        return lines
    return [f"{prefix}{_yaml_scalar(value)}"]


def _render_provider_catalog(data: Mapping[str, Any]) -> str:
    return "\n".join(_render_yaml(data)) + "\n"


def dogfood_config() -> dict[str, Any]:
    """Return a validated dogfood-shaped config dict without reading root code-mower.yml."""
    cfg = copy.deepcopy(cm_config.load_config(STARTER_CONFIG))
    cfg["project"]["name"] = "code-mower"
    cfg["repositories"] = [{"slug": "codemower-ai/code-mower", "default_branch": "main"}]
    cfg["audit"]["max_pr_lines"] = 600
    cfg["audit"]["p2_round_limit"] = "6"
    cfg["publication"] = {"include_structured_findings": True}

    owner = cfg["owner_surface"]
    owner["owner_login"] = ""
    owner["status_issue"] = ""
    owner["gate_health_cron"] = "*/15 * * * *"
    owner["lane_runner_builders"] = ["codex", "claude"]

    bi = cfg["builder_identity"]
    bi["labels"].update({
        "builder:gitar": "gitar",
        "builder:grok-build": "cursor",
        "builder:muse": "muse",
    })
    bi["authors"]["grok-build[bot]"] = "cursor"
    bi["branch_prefixes"]["grok-build/"] = "cursor"
    bi["trailers"].update({
        "CODE_MOWER_BUILDER:grok-build": "cursor",
        "CODE_MOWER_BUILDER:muse": "muse",
    })

    lanes = {name: cfg["lanes"][name] for name in ("codex", "claude_audit", "gitar", "muse_cli")}
    lanes["gitar"].pop("enabled_by_default", None)
    cfg["lanes"] = lanes
    cfg["profiles"] = {
        "recommended": {
            "description": "Code Mower dogfood merge gate reviewers",
            "lanes": ["codex", "claude_audit"],
        },
        "third_peer": {
            "description": "Merge gate reviewers plus informational peer signals",
            "lanes": ["codex", "claude_audit", "gitar", "muse_cli"],
        },
        "cli_research": {
            "description": "Experimental local CLI reviewer lanes under calibration",
            "lanes": ["muse_cli"],
        },
    }
    return cfg


def write_dogfood_config(dest_dir: Path, filename: str = "code-mower.yml") -> Path:
    """Write ``dogfood_config()`` to ``dest_dir / filename`` as subset-compatible YAML."""
    path = dest_dir / filename
    path.write_text("\n".join(_render_yaml(dogfood_config())) + "\n", encoding="utf-8")
    return path
