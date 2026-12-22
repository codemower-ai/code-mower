"""Shared in-memory/temp fixtures replacing checked-in root config & legacy workflows.

Decouples tests from reading root ``code-mower.yml`` or checked-in legacy
``.github/workflows/*.yml`` files directly off disk while preserving full
template rendering, config loading, and contract validation.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from code_mower import config as cm_config, init as cm_init
from code_mower.package_rendering import _render_yaml

ROOT = Path(__file__).resolve().parents[1]
STARTER_CONFIG = ROOT / "src/code_mower/templates/code-mower.example.yml"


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


def materialize_workflows(
    dest_dir: Path,
    *,
    cfg: dict[str, Any] | None = None,
    profile_id: str = "recommended",
) -> Path:
    """Render and materialize recommended workflows into ``dest_dir`` from templates."""
    plan = cm_init.render_init_plan(
        dogfood_config() if cfg is None else cfg,
        profile_id=profile_id,
        package_mode=True,
        repo_root=dest_dir,
    )
    cm_init.apply_init_plan(plan, dest_dir, source_root=ROOT)
    return dest_dir
