"""Fleet CLI entrypoint (`code-mower fleet`) and shared git-tree validation helpers."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import json
from pathlib import Path
import re
import sys
from typing import Any

from . import fleet_exec
from .doctor_checks.models import STATUS_FAIL, STATUS_PASS

UPSTREAM_REPO = "codemower-ai/code-mower"
DEFAULT_TIMEOUT, MAX_TIMEOUT, MAX_WORKFLOW_FILES = 15.0, 60.0, 25
_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}\Z")

GhApiFn = Callable[..., tuple[Any | None, int | None, str | None]]


def _safe_ref(name: str) -> bool:
    return (
        bool(name)
        and len(name) <= 255
        and not name.startswith("/")
        and not name.endswith("/")
        and ".." not in name
        and "//" not in name
        and "@{" not in name
        and not any(c in ":~^?*[\\" or c.isspace() or ord(c) < 32 for c in name)
    )


def _verify_regular_git_path(
    gh_api: GhApiFn,
    repo: str,
    base_tree: str,
    rel_path: str,
    *,
    tree_cache: dict[str, Mapping[str, Mapping[str, Any]]],
    timeout: float,
) -> tuple[str | None, str | None]:
    cur_tree, parts = base_tree, [p for p in rel_path.split("/") if p]
    for idx, seg in enumerate(parts):
        if cur_tree not in tree_cache:
            t_obj, _, t_err = gh_api(f"repos/{repo}/git/trees/{cur_tree}", timeout=timeout)
            if t_err is not None or not isinstance(t_obj, Mapping) or not isinstance(t_obj.get("tree"), list) or bool(t_obj.get("truncated")):
                return None, f"cannot verify git tree for {rel_path}: {t_err or 'invalid or truncated tree'}"
            tree_cache[cur_tree] = {str(e["path"]): e for e in t_obj["tree"] if isinstance(e, Mapping) and isinstance(e.get("path"), str)}
        entry = tree_cache[cur_tree].get(seg)
        if not isinstance(entry, Mapping):
            return None, f"git tree entry missing for {rel_path}"
        mode, etype = str(entry.get("mode") or ""), str(entry.get("type") or "")
        if idx < len(parts) - 1:
            if mode != "040000" or etype != "tree" or not _SHA40_RE.fullmatch(nxt := str(entry.get("sha") or "")):
                return None, f"non-directory parent {seg!r} (mode={mode or 'unknown'})"
            cur_tree = nxt
        else:
            if mode not in {"100644", "100755"} or etype != "blob":
                return None, f"non-regular file mode {mode or 'unknown'} (type={etype or 'unknown'})"
            return mode, None
    return None, "empty path"


def main_fleet(argv: Sequence[str] | None = None) -> int:
    from . import doctor_fleet as df

    raw_args = list(sys.argv[1:] if argv is None else argv)
    if raw_args[:1] == ["doctor"]:
        return df.main(raw_args[1:])
    if raw_args[:1] == ["heartbeat"]:
        from . import fleet_heartbeat

        return fleet_heartbeat.main(raw_args[1:])
    p = argparse.ArgumentParser(
        prog="code-mower fleet",
        description="Manage fleet config, fleet doctor audits, and heartbeats.",
    )
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", add_help=False, help="Run `code-mower doctor --fleet` checks.")
    sub.add_parser("heartbeat", add_help=False, help="Run a daily transition-only fleet health heartbeat.")
    init_p = sub.add_parser(
        "init-config",
        aliases=["config"],
        help="Write ~/.config/code-mower/fleet.json (0600) for zero-flag fleet commands.",
    )
    for flags, kw in (
        (("--repos", "--fleet-repos"), {"dest": "repos", "action": "append", "default": None}),
        (("--worker-host",), {"default": None}),
        (("--runners-host",), {"default": None}),
        (("--cloud-gate-url",), {"default": None}),
        (("--gate-app-slug",), {"default": None}),
        (("--fleet-config",), {"type": Path, "default": None}),
        (("--force",), {"action": "store_true"}),
        (("--json",), {"action": "store_true"}),
    ):
        init_p.add_argument(*flags, **kw)
    args = p.parse_args(raw_args)
    if args.command in {"init-config", "config"}:
        try:
            cfg_path, cfg_data = df.init_fleet_config(
                repos=args.repos,
                worker_host=args.worker_host,
                runners_host=args.runners_host,
                cloud_gate_url=args.cloud_gate_url,
                gate_app_slug=args.gate_app_slug,
                fleet_config=args.fleet_config,
                force=bool(args.force),
            )
        except (ValueError, OSError, fleet_exec.RunnerError) as exc:
            print(
                json.dumps({"status": STATUS_FAIL, "error": str(exc)}, indent=2, sort_keys=True) if args.json else f"error: {exc}",
                file=sys.stdout if args.json else sys.stderr,
            )
            return 1
        print(
            json.dumps({"status": STATUS_PASS, "path": str(cfg_path), "config": cfg_data}, indent=2, sort_keys=True)
            if args.json
            else f"Wrote fleet config: {cfg_path} ({len(cfg_data['repos'])} repo(s))\n",
            end="\n" if args.json else "",
        )
        return 0
    raise AssertionError(f"unhandled fleet command: {args.command}")
