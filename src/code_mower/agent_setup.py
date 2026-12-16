#!/usr/bin/env python3
"""Default AI builder detection and user config (`code-mower agent`)."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NoReturn

from . import agent_sync_rules, builder_lineage, pr_budget

AGENT_CONFIG_SCHEMA = "code_mower.agent_config.v1"
AGENT_SETUP_SCHEMA = "code_mower.agent_setup.v1"
AGENT_INSTALL_HOOKS_SCHEMA = "code_mower.agent_install_hooks.v1"
MANAGED_PRE_PUSH_MARKER = "# CODE_MOWER_MANAGED_PRE_PUSH_HOOK"
AGENT_STATUS_SCHEMA = "code_mower.agent_status.v1"
AGENT_ERROR_SCHEMA = "code_mower.agent_error.v1"
AGENT_RULES_PATH = ".code-mower/AGENT_RULES.md"
CONFIG_FILENAME, MAX_CONFIG_BYTES, EXIT_OK, EXIT_ERROR = "agent.json", 64 * 1024, 0, 2

_SAFE_BUILDER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_FALSY_ENV_VALUES = frozenset({"", "0", "false", "no", "off"})
_STATUS_SOURCE_LABELS = {
    "heuristic": "live session env",
}
_HEURISTIC_EXACT = {
    "CLAUDECODE": "claude",
    "CLAUDE_CODE_ENTRYPOINT": "claude",
    "CODEX_SANDBOX": "codex",
    "CODEX_CI": "codex",
    "CODEX_THREAD_ID": "codex",
    "CURSOR_AGENT": "cursor",
    "CURSOR_TRACE_ID": "cursor",
    "DEVIN_SESSION_ID": "devin",
    "ANTIGRAVITY_AGENT": "antigravity",
    "ANTIGRAVITY_CONVERSATION_ID": "antigravity",
    "ANTIGRAVITY_SESSION_ID": "antigravity",
    "AGY_SESSION_ID": "antigravity",
}


class AgentSetupError(ValueError):
    """Expected configuration or builder-detection error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def canonicalize_builder(raw: object) -> str:
    """Validate and normalize a single builder vendor alias."""
    if not isinstance(raw, str) or not raw.strip():
        raise AgentSetupError("UNKNOWN_BUILDER", "builder vendor must be a non-empty canonical provider name")
    from . import preflight

    try:
        provider, family = preflight.normalize_builder_vendor(raw)
        canonical = (
            ("grok-build" if family == "xai" else family)
            if preflight.normalize_builder_vendor(provider) != (provider, family)
            else provider
        )
        builder_lineage.normalize_builder_trailer_token(canonical)
    except (preflight.PreflightError, builder_lineage.ContractError) as exc:
        raise AgentSetupError(
            "UNKNOWN_BUILDER",
            "unrecognized builder vendor; pass a canonical provider (e.g. antigravity, codex, claude, cursor, devin, human)",
        ) from exc
    if _SAFE_BUILDER_RE.fullmatch(canonical) is None:
        raise AgentSetupError("UNKNOWN_BUILDER", "resolved builder vendor contains unsupported characters")
    return canonical


def resolve_config_path(env: Mapping[str, str] | None = None) -> Path | None:
    """Resolve `${CODE_MOWER_CONFIG_DIR:-~/.config/code-mower}/agent.json` (`None` for isolated env without home)."""
    effective = os.environ if env is None else env
    home = str(effective.get("HOME") or effective.get("USERPROFILE") or "").strip()
    try:
        if explicit := str(effective.get("CODE_MOWER_CONFIG_DIR") or "").strip():
            if (explicit == "~" or explicit.startswith(("~/", "~\\"))) and home:
                base = Path(home) / explicit[2:] if len(explicit) > 2 else Path(home)
            else:
                base = Path(explicit).expanduser()
            return base / CONFIG_FILENAME
        if env is None:
            return Path.home() / ".config" / "code-mower" / CONFIG_FILENAME
    except (RuntimeError, OSError) as exc:
        raise AgentSetupError("CONFIG_ERROR", "unable to resolve agent config directory") from exc
    return (Path(home) / ".config" / "code-mower" / CONFIG_FILENAME) if home else None


def _lstat_or_none(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AgentSetupError("CONFIG_ERROR", "unable to inspect agent config path") from exc


def _inspect_config_path(config_path: Path) -> tuple[os.stat_result | None, os.stat_result | None]:
    parent_st = _lstat_or_none(config_path.parent)
    if parent_st is not None and stat.S_ISLNK(parent_st.st_mode):
        raise AgentSetupError("INVALID_CONFIG", "agent config path must not be a symlink")
    if parent_st is not None and not stat.S_ISDIR(parent_st.st_mode):
        raise AgentSetupError("CONFIG_ERROR", "agent config parent path is not a directory")
    file_st = _lstat_or_none(config_path) if parent_st is not None else None
    if file_st is not None and stat.S_ISLNK(file_st.st_mode):
        raise AgentSetupError("INVALID_CONFIG", "agent config path must not be a symlink")
    return parent_st, file_st


def _read_agent_config(config_path: Path) -> str | None:
    _, file_st = _inspect_config_path(config_path)
    if file_st is None:
        return None
    if not stat.S_ISREG(file_st.st_mode) or file_st.st_size > MAX_CONFIG_BYTES:
        raise AgentSetupError("INVALID_CONFIG", "agent config path must be a regular file within size limit")
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise AgentSetupError("CONFIG_ERROR", "unable to read agent.json configuration") from exc
    except (ValueError, RecursionError) as exc:
        raise AgentSetupError("INVALID_CONFIG", "agent config is not valid JSON") from exc
    if not isinstance(data, dict) or data.get("schema") != AGENT_CONFIG_SCHEMA:
        raise AgentSetupError("INVALID_CONFIG", f"agent.json must be a JSON object with schema {AGENT_CONFIG_SCHEMA!r}")
    return canonicalize_builder(data.get("builder"))


def _detect_heuristic_builder(env: Mapping[str, str]) -> str | None:
    matched = {
        canonicalize_builder(vendor)
        for key, val in env.items()
        if isinstance(val, str)
        and val.strip().lower() not in _FALSY_ENV_VALUES
        and (vendor := _HEURISTIC_EXACT.get(key)) is not None
    }
    if len(matched) > 1:
        raise AgentSetupError(
            "AMBIGUOUS_BUILDER",
            f"multiple AI agent environments detected ({', '.join(sorted(matched))}); pass --builder or set CODE_MOWER_BUILDER",
        )
    return next(iter(matched), None)


def resolve_default_builder(env: Mapping[str, str] | None = None) -> tuple[str | None, str]:
    """Resolve default builder in priority order: `CODE_MOWER_BUILDER` > live session sentinel > `agent.json`."""
    effective = os.environ if env is None else env
    if (env_builder := effective.get("CODE_MOWER_BUILDER")) is not None and env_builder.strip():
        return canonicalize_builder(env_builder), "env"
    if (detected := _detect_heuristic_builder(effective)) is not None:
        return detected, "heuristic"
    if (config_path := resolve_config_path(env)) is not None and (configured := _read_agent_config(config_path)) is not None:
        return configured, "config"
    return None, "none"


def write_agent_config(builder: str, *, env: Mapping[str, str] | None = None) -> Path:
    """Atomically write `agent.json` with `0o600` permissions."""
    canonical, config_path = canonicalize_builder(builder), resolve_config_path(env)
    if config_path is None:
        raise AgentSetupError("CONFIG_ERROR", "unable to determine config directory; set CODE_MOWER_CONFIG_DIR or HOME")
    _inspect_config_path(config_path)
    payload = json.dumps({"schema": AGENT_CONFIG_SCHEMA, "builder": canonical}, indent=2, sort_keys=True) + "\n"
    tmp_path: Path | None = None
    try:
        config_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _inspect_config_path(config_path)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=config_path.parent, prefix=".agent.json.", suffix=".tmp", delete=False
        ) as fh:
            tmp_path = Path(fh.name)
            os.chmod(tmp_path, 0o600)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, config_path)
        os.chmod(config_path, 0o600)
    except OSError as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise AgentSetupError("CONFIG_ERROR", "failed to write agent.json configuration") from exc
    return config_path


def run_agent_setup(*, builder: str | None = None, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Configure default builder in `agent.json` and return canonical provenance details."""
    canonical, source = (canonicalize_builder(builder), "flag") if builder is not None else resolve_default_builder(env=env)
    if canonical is None:
        raise AgentSetupError("MISSING_BUILDER", "could not auto-detect active builder vendor; pass --builder <vendor>")
    config_path = write_agent_config(canonical, env=env)
    return {
        "schema": AGENT_SETUP_SCHEMA,
        "builder": canonical,
        "detected_source": source,
        "config_path": str(config_path),
        "commit_trailer": f"CODE_MOWER_BUILDER:{canonical}",
        "agent_rules_path": AGENT_RULES_PATH,
    }


def run_agent_status(*, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Return current detected builder, source, config path, and canonical commit trailer."""
    builder, source = resolve_default_builder(env=env)
    config_path = resolve_config_path(env)
    file_st = _inspect_config_path(config_path)[1] if config_path is not None else None
    config_exists = bool(file_st is not None and stat.S_ISREG(file_st.st_mode))
    return {
        "schema": AGENT_STATUS_SCHEMA,
        "builder": builder,
        "source": source,
        "config_path": str(config_path) if config_path else None,
        "config_exists": config_exists,
        "commit_trailer": f"CODE_MOWER_BUILDER:{builder}" if builder else None,
    }


_PRE_PUSH_CHECKS = r"""
die() { printf '%s\n' "Code Mower: $1" >&2; exit 1; }
while IFS=' ' read -r local_ref local_sha remote_ref remote_sha; do
    case "$local_sha" in *[!0]*) ;; *) continue ;; esac
    case "$local_ref" in refs/tags/*) continue ;; esac
    git rev-parse --verify --quiet "${BASE_REF}^{commit}" >/dev/null 2>&1 ||
        die "Missing base $BASE_REF. Fetch it or reinstall with --base."
    message=$(git log -1 --format=%B "$local_sha") || die "Cannot read commit $local_sha for $remote_ref (currently $remote_sha)"
    printf '%s\n' "$message" | awk '
        { sub(/\r$/, "") }
        !NF { gap = 1; next }
        gap { separated = seen; found = bad = gap = 0 }
        { seen = 1 }
        /^CODE_MOWER_BUILDER:[[:space:]]*[^[:space:]]/ { found = 1 }
        !/^[[:alnum:]_-]+:/ && !/^[[:blank:]]/ { bad = 1 }
        END { exit !(separated && found && !bad) }
    ' || die "Add a CODE_MOWER_BUILDER:<vendor> trailer after a blank line to $local_sha"
    [ "${CODE_MOWER_ALLOW_OVERSIZED:-0}" = "1" ] && continue
    numstat=$(git diff --numstat --no-ext-diff --no-textconv "${BASE_REF}...${local_sha}" --) ||
        die "Cannot compare $local_sha with $BASE_REF"
    printf '%s\n' "$numstat" | awk -v max_loc="$MAX_LOC" -v max_files="$MAX_FILES" '
        NF { files++; if ($1 ~ /^[0-9]+$/ && $2 ~ /^[0-9]+$/) loc += $1 + $2 }
        END {
            if (loc > max_loc || files > max_files) {
                printf "PR budget exceeded (%d/%d LOC, %d/%d files). Split the PR or set CODE_MOWER_ALLOW_OVERSIZED=1 for an exception.\n", loc, max_loc, files, max_files
                exit 1
            }
        }
    ' >&2 || exit 1
done
"""


def run_agent_install_hooks(
    *, repo_root: Path | str = ".", base_ref: str = "origin/main",
    max_loc: int = pr_budget.DEFAULT_MAX_LOC, max_files: int = pr_budget.DEFAULT_MAX_FILES, force: bool = False,
) -> dict[str, Any]:
    """Install the local size and provenance checks in Git's effective hooks directory."""
    from .preflight import SAFE_GIT_REF_RE

    if not isinstance(base_ref, str) or not SAFE_GIT_REF_RE.fullmatch(base_ref) or ".." in base_ref:
        raise AgentSetupError("INVALID_ARGS", "invalid git base ref")
    if any(type(val) is not int or val < 1 for val in (max_loc, max_files)):
        raise AgentSetupError("INVALID_ARGS", "max-loc and max-files must be positive integers")
    repo_dir = Path(repo_root).resolve()
    if not repo_dir.is_dir():
        raise AgentSetupError("INVALID_ARGS", "repo-root must be an existing directory")
    try:
        proc = subprocess.run(["git", "rev-parse", "--git-path", "hooks/pre-push"], cwd=repo_dir,
                              capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise AgentSetupError("GIT_ERROR", "cannot locate git hooks directory") from exc
    if proc.returncode or not proc.stdout.strip():
        raise AgentSetupError("GIT_ERROR", "cannot locate git hooks directory")
    hook_path = repo_dir / proc.stdout.rstrip("\r\n")
    parent = hook_path.parent

    def hook_state() -> tuple[int, ...] | None:
        if not hook_path.exists(follow_symlinks=False):
            return None
        st = hook_path.lstat()
        if not stat.S_ISREG(st.st_mode):
            raise AgentSetupError("HOOK_REFUSED", "pre-push must be a regular non-symlink file")
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns

    tmp_path = None
    try:
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            raise AgentSetupError("HOOK_REFUSED", "hooks directory must be a non-symlink directory")
        existing = hook_state()
        if existing and not force:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(hook_path, flags), "rb") as fh:
                content = fh.read(1024 * 1024 + 1)
            if len(content) > 1024 * 1024:
                raise AgentSetupError("HOOK_REFUSED", "pre-push exceeds 1 MiB; pass --force to overwrite")
            if MANAGED_PRE_PUSH_MARKER.encode() not in content.splitlines():
                raise AgentSetupError("HOOK_EXISTS", "existing non-Code-Mower pre-push hook found; pass --force to overwrite")
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=parent, delete=False) as fh:
            tmp_path = Path(fh.name)
            fh.write(f"#!/bin/sh\n{MANAGED_PRE_PUSH_MARKER}\nBASE_REF='{base_ref}'\nMAX_LOC={max_loc}\nMAX_FILES={max_files}\n")
            fh.write(_PRE_PUSH_CHECKS)
            fh.flush()
            if hasattr(os, "fchmod"):
                os.fchmod(fh.fileno(), 0o755)
            else:
                tmp_path.chmod(0o755)
            os.fsync(fh.fileno())
        if parent.is_symlink() or hook_state() != existing:
            raise AgentSetupError("HOOK_REFUSED", "pre-push hook changed during installation; retry")
        os.replace(tmp_path, hook_path)
        tmp_path = None
    except OSError as exc:
        raise AgentSetupError("HOOK_REFUSED", "cannot safely install pre-push hook") from exc
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return {"schema": AGENT_INSTALL_HOOKS_SCHEMA, "hook_path": str(hook_path),
            "base_ref": base_ref, "max_loc": max_loc, "max_files": max_files}


class _AgentArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise AgentSetupError("INVALID_ARGS", "invalid agent CLI arguments; run 'code-mower agent --help' for usage")


def _build_parser() -> argparse.ArgumentParser:
    parser = _AgentArgumentParser(
        prog="code-mower agent",
        description="Configure default AI builder identity and sync global builder rules.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    setup_p = sub.add_parser(
        "setup",
        help="Save a single-agent fallback builder in user config (leave unset on multi-agent workstations).",
        description=(
            "Save a single-agent fallback builder in agent.json. "
            "Do not run this on multi-agent workstations; leave agent.json unset and pass --builder <vendor> directly to preflight/other commands instead."
        ),
    )
    setup_p.add_argument("--builder", default=None, help="Canonical AI builder vendor (auto-detected if omitted).")
    setup_p.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    status_p = sub.add_parser("status", help="Show detected builder, source, config path, and commit trailer.")
    status_p.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    sync_p = sub.add_parser("sync-rules", help="Sync evergreen Code Mower global builder rules across local AI tools.")
    agent_sync_rules.add_sync_rules_arguments(sync_p)
    hooks = sub.add_parser("install-hooks", help="Install local pre-push budget and builder checks.")
    hooks.add_argument("--repo-root", default=".")
    hooks.add_argument("--base", default="origin/main")
    hooks.add_argument("--max-loc", type=int, default=pr_budget.DEFAULT_MAX_LOC)
    hooks.add_argument("--max-files", type=int, default=pr_budget.DEFAULT_MAX_FILES)
    hooks.add_argument("--force", action="store_true", help="Overwrite an existing unmanaged pre-push hook.")
    hooks.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None, *, env: Mapping[str, str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in raw_argv
    try:
        args = _build_parser().parse_args(raw_argv)
        want_json = bool(args.json)
        if args.command == "sync-rules":
            return agent_sync_rules.run_sync_rules_cli(args, env=env)
        if args.command == "install-hooks":
            payload = run_agent_install_hooks(repo_root=args.repo_root, base_ref=args.base, max_loc=args.max_loc,
                                              max_files=args.max_files, force=args.force)
        else:
            payload = run_agent_setup(builder=args.builder, env=env) if args.command == "setup" else run_agent_status(env=env)
    except (AgentSetupError, agent_sync_rules.AgentSyncError) as exc:
        out_msg = (
            json.dumps({"schema": AGENT_ERROR_SCHEMA, "error_code": exc.code, "message": exc.message}, indent=2, sort_keys=True)
            if want_json
            else f"agent error [{exc.code}]: {exc.message}"
        )
        print(out_msg, file=sys.stdout if want_json else sys.stderr)
        return EXIT_ERROR
    if want_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif payload["schema"] == AGENT_INSTALL_HOOKS_SCHEMA:
        print(f"Installed pre-push hook: {payload['hook_path']} "
              f"(base {payload['base_ref']}, {payload['max_loc']} LOC, {payload['max_files']} files)")
    elif payload["schema"] == AGENT_SETUP_SCHEMA:
        detected_label = _STATUS_SOURCE_LABELS.get(payload["detected_source"], payload["detected_source"])
        print(
            f"Configured default builder: {payload['builder']} (source: {detected_label})\n"
            f"Config written: {payload['config_path']}\n"
            f"Commit trailer: {payload['commit_trailer']}\n"
            f"Agent rules: see {payload['agent_rules_path']} for repository provenance and preflight conventions."
        )
    else:
        source_label = _STATUS_SOURCE_LABELS.get(payload["source"], payload["source"])
        cfg_state = (
            "present"
            if payload["config_exists"]
            else "not set - optional when live session is detected"
        )
        print(
            f"Builder: {payload['builder'] or 'none'} (source: {source_label})\n"
            f"Fallback config: {payload['config_path'] or 'unresolved'} ({cfg_state})\n"
            f"Commit trailer: {payload['commit_trailer'] or 'none'}"
        )
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
