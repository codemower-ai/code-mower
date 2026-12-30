#!/usr/bin/env python3
"""Fleet upgrade CLI dispatcher for Code Mower v4.0 zero-workflow Cloud Gate."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
import re
import sys

UPGRADE_REPORT_SCHEMA = "code_mower.upgradeReport.v1"
EXIT_OK, EXIT_DRIFT, EXIT_ERROR = 0, 1, 2
KNOWN_TOKEN_PREFIX_RE = re.compile(r"\b(?:github_pat|gh[pousr])_[A-Za-z0-9_]+\b")
V4_ZERO_WORKFLOW_GUIDANCE = (
    "Code Mower v4.0 uses zero-workflow Cloud Gate with .code-mower/policy.yml; "
    "run 'code-mower init --apply' for repo setup or 'code-mower upgrade --fleet' to upgrade your fleet."
)


class UpgradeError(RuntimeError):
    """Fail-closed error for invalid upgrade invocations or managed paths."""


def _sanitize_error_message(msg: str) -> str:
    return KNOWN_TOKEN_PREFIX_RE.sub("[REDACTED_LITERAL]", msg)


def _validate_managed_path(repo_root: Path, rel_path: str) -> Path:
    path_obj = Path(rel_path)
    if (
        not rel_path
        or "\\" in rel_path
        or any(ord(c) < 32 or ord(c) == 127 for c in rel_path)
        or path_obj.is_absolute()
        or not path_obj.parts
        or any(p in {"", ".", ".."} for p in path_obj.parts)
    ):
        raise UpgradeError(f"unsafe managed path: {rel_path!r}")
    cur = repo_root
    for idx_part, part in enumerate(path_obj.parts):
        cur = cur / part
        if cur.is_symlink():
            raise UpgradeError(f"refusing symlink at managed path: {rel_path}")
        if idx_part < len(path_obj.parts) - 1 and cur.exists() and not cur.is_dir():
            raise UpgradeError(f"managed path parent is not a directory: {rel_path}")
    if cur.exists() and cur.is_dir():
        raise UpgradeError(f"managed path is a directory, expected file: {rel_path}")
    try:
        cur.resolve().relative_to(repo_root.resolve())
    except ValueError as exc:
        raise UpgradeError(f"managed path escapes repo root: {rel_path}") from exc
    return cur


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="code-mower upgrade",
        description="Upgrade your Code Mower fleet (`--fleet`) on v4.0 zero-workflow Cloud Gate.",
    )
    mg = p.add_mutually_exclusive_group()
    mg.add_argument("--dry-run", action="store_true", help="Preview upgrade actions without modifying state")
    mg.add_argument("--apply", action="store_true", help="Apply fleet upgrade actions")
    for flgs, kw in (
        (("--fleet",), {"action": "store_true", "help": "Orchestrate a fleet upgrade (Cloud Gate verify, local CLI, drained remote SSH worker, fleet doctor)"}),
        (("--version", "--target-version"), {"dest": "version", "default": None, "help": "Target release version for --fleet (default: latest PyPI)"}),
        (("--fleet-config",), {"type": Path, "default": None, "help": "Path to fleet.json for --fleet"}),
        (("--cloud-gate-url",), {"default": None, "help": "Cloud Gate URL for --fleet"}),
        (("--cloud-gate-timeout",), {"type": float, "default": None, "help": "Seconds to wait for Cloud Gate /readyz convergence (--fleet)"}),
        (("--worker-host",), {"default": None, "help": "Remote SSH host (or user@host) running the audit worker for --fleet"}),
        (("--worker-id",), {"default": None, "help": "Drain target for --fleet (must be '*' when upgrading workers)"}),
        (("--drain-timeout",), {"type": float, "default": None, "help": "Seconds to wait for in-flight worker jobs to drain (--fleet)"}),
        (("--settle-timeout",), {"type": float, "default": None, "help": "Seconds to wait for upgraded worker heartbeat convergence (--fleet)"}),
        (("--env-file",), {"type": Path, "default": None, "help": "Worker env file containing CODE_MOWER_WORKER_TOKEN (--fleet)"}),
        (("--allow-insecure-localhost",), {"action": "store_true", "help": "Allow http://localhost control-plane URLs for local dev (--fleet)"}),
        (("--skip-local",), {"action": "store_true", "help": "Skip local CLI upgrade (--fleet)"}),
        (("--skip-cloud-gate",), {"action": "store_true", "help": "Skip Cloud Gate /readyz verification (--fleet)"}),
        (("--skip-worker",), {"action": "store_true", "help": "Skip worker drain/upgrade (--fleet)"}),
        (("--skip-doctor",), {"action": "store_true", "help": "Skip post-upgrade fleet doctor (--fleet)"}),
        (("--skip-smoke",), {"action": "store_true", "help": "Skip worker provider smoke in post-upgrade fleet doctor (--fleet)"}),
    ):
        p.add_argument(*flgs, **kw)
    p.add_argument("--json", action="store_true", help="Emit JSON report")
    args = p.parse_args(argv)
    fleet_only_used = any((
        args.version is not None, args.fleet_config is not None, args.cloud_gate_url is not None,
        args.worker_host is not None, args.worker_id is not None, args.env_file is not None,
        args.allow_insecure_localhost, args.skip_local, args.skip_cloud_gate, args.skip_worker,
        args.skip_doctor, args.skip_smoke, args.cloud_gate_timeout is not None,
        args.drain_timeout is not None, args.settle_timeout is not None,
    ))
    if args.fleet:
        from . import upgrade_fleet

        return upgrade_fleet.main_fleet_upgrade(args)
    if fleet_only_used:
        msg = "fleet-only upgrade flags require --fleet"
        if args.json:
            print(json.dumps({
                "schema": UPGRADE_REPORT_SCHEMA,
                "mode": "error",
                "status": "error",
                "error": msg,
                "validation": {"config_valid": False, "actionlint": "skipped"},
            }, indent=2, sort_keys=True))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return EXIT_ERROR
    if args.dry_run:
        if args.json:
            print(json.dumps({
                "schema": UPGRADE_REPORT_SCHEMA,
                "mode": "dry-run",
                "status": "ok",
                "message": V4_ZERO_WORKFLOW_GUIDANCE,
                "files": [],
                "warnings": [],
                "summary": {"created": 0, "updated": 0, "unchanged": 0, "preserved": 0},
                "validation": {"config_valid": None, "actionlint": "skipped"},
            }, indent=2, sort_keys=True))
        else:
            print(V4_ZERO_WORKFLOW_GUIDANCE)
        return EXIT_OK
    if args.json:
        print(json.dumps({
            "schema": UPGRADE_REPORT_SCHEMA,
            "mode": "apply" if args.apply else "error",
            "status": "error",
            "error": V4_ZERO_WORKFLOW_GUIDANCE,
            "validation": {"config_valid": False, "actionlint": "skipped"},
        }, indent=2, sort_keys=True))
    else:
        print(V4_ZERO_WORKFLOW_GUIDANCE, file=sys.stderr)
    return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
